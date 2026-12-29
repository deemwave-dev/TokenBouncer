"""
TokenBouncer — Deterministic CLI Interceptor & Lossless CCR Engine (cli_interceptor.py)
======================================================================================
Executes shell/test commands locally with shell=False, saves unadulterated stdout/stderr
to a content-addressed 50-file ring buffer (.tokenbouncer/cache/<8-char-sha>.log), and
returns ONLY the exit status + failing assertion lines + a reversible pointer.

Includes:
1. Lossless CCR (Compress-Cache-Retrieve) with hash IDs (#7f9a)
2. 50-file auto-pruning ring buffer
3. Pre-execution 3-Strike Velocity Circuit Breaker with normalized jitter-stripping
4. Bounded dual-purpose bouncer_peek (120-line hard cap for logs or raw file lines)
5. Workspace path boundary enforcement and strict fail-open telemetry
"""

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from tokenbouncer.config import (
    _find_enclosing_project_root,
    _has_parent_traversal,
    _is_sensitive_path,
    get_default_timeout,
    get_logger,
    get_tokenbouncer_dir,
    resolve_workspace_root,
    set_session_project_root,
    validate_workspace_path,
)
from tokenbouncer.meter import GLOBAL_METER, emit_hud_pill, is_tokenbouncer_disabled, sanitize_secrets
from tokenbouncer.state_db import GLOBAL_STATE_DB, StateDB

logger = get_logger(__name__)

MAX_CACHE_FILES = 50
MAX_PEEK_LINES = 120
MAX_MULTI_PEEK_LINES = 180
MAX_PEEK_LINE_CHARS = 300
MAX_PRUNE_LINE_CHARS = 500
MAX_PRUNED_OUTPUT_CHARS = 16_000
MAX_PRUNED_OUTPUT_BYTES = 16_384
MAX_PEEK_OUTPUT_CHARS = 20_000
MAX_PEEK_OUTPUT_BYTES = 20_480

_STANDALONE_SHELL_OPERATORS = frozenset({"&", "&&", "||", "|", ";", "^", ">", ">>", "<", "<<"})
_WIN_BATCH_METACHARS = ("&", "|", "<", ">", "^", "\r", "\n", "%")
_WIN_BATCH_DELAYED_EXPANSION_RE = re.compile(r"![^!\r\n]+!")
_NULL_DEVICE_NAMES = frozenset({"/dev/null", "nul", "-"})
_SENSITIVE_GLOB_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".pkcs12")
_SENSITIVE_GLOB_PREFIXES = (
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".pgpass",
    ".htpasswd",
    "kubeconfig",
)
_SENSITIVE_GLOB_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})


def _get_state_db(cwd: Optional[str] = None) -> StateDB:
    """Return a workspace-scoped StateDB while honoring explicit test-patched GLOBAL_STATE_DB."""
    if not isinstance(GLOBAL_STATE_DB, StateDB) or GLOBAL_STATE_DB._explicit_db_path is not None:
        return GLOBAL_STATE_DB
    if cwd:
        return StateDB(cwd=cwd)
    return GLOBAL_STATE_DB


def detect_shell_operator(command: Union[str, Sequence[str]]) -> Optional[str]:
    """Detect unquoted shell operators (&, &&, ||, |, ;, ^, >, <, `, $(), newlines, and Windows .cmd/.bat metacharacters)."""
    if isinstance(command, Sequence) and not isinstance(command, (str, bytes)):
        tokens = [str(t) for t in command]
        for token in tokens:
            tok = token.strip()
            if tok in _STANDALONE_SHELL_OPERATORS:
                return tok
        is_batch_ctx = bool(tokens) and (
            tokens[0].strip().lower().endswith((".cmd", ".bat"))
            or _normalize_exe_name(tokens[0]) == "cmd"
        )
        if is_batch_ctx:
            for arg in tokens[1:]:
                for meta in _WIN_BATCH_METACHARS:
                    if meta in arg:
                        return "\\n" if meta == "\n" else ("\\r" if meta == "\r" else meta)
                delayed = _WIN_BATCH_DELAYED_EXPANSION_RE.search(arg)
                if delayed:
                    return delayed.group(0)
        return None

    if not isinstance(command, str):
        return None

    in_single = False
    in_double = False
    is_win_batch_prefix = bool(
        re.match(
            r"""^\s*(?:"[^"]+\.(?:cmd|bat)"|'[^']+\.(?:cmd|bat)'|\S+\.(?:cmd|bat)|(?:"[^"]*[/\\])?cmd(?:\.exe)?"?)(?:\s|$)""",
            command,
            re.IGNORECASE,
        )
    )
    if is_win_batch_prefix:
        delayed = _WIN_BATCH_DELAYED_EXPANSION_RE.search(command)
        if delayed:
            return delayed.group(0)
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\n":
            return "\\n"
        if ch == "\r":
            return "\\r"

        if in_single:
            if ch == "'":
                in_single = False
                i += 1
                continue
            # Windows cmd.exe does not treat single quotes as quoting boundaries
            if os.name == "nt" or is_win_batch_prefix:
                if ch == "&" and i + 1 < n and command[i + 1] == "&":
                    return "&&"
                if ch == "&":
                    return "&"
                if ch == "|" and i + 1 < n and command[i + 1] == "|":
                    return "||"
                if ch in ("|", "^", ">", "<"):
                    return ch
            i += 1
            continue

        # Backslash only escapes quotes or backslash itself (never swallows & | ^ ; > < on Windows paths)
        if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "'", "\\"):
            i += 2
            continue

        if in_double:
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == "`":
                return "`"
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                return "$("
            if is_win_batch_prefix and ch in ("&", "|", "<", ">", "^", "%"):
                return ch
            i += 1
            continue

        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "`":
            return "`"
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            return "$("
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            return "&&"
        if ch == "&":
            return "&"
        if ch == "|" and i + 1 < n and command[i + 1] == "|":
            return "||"
        if ch == "|":
            return "|"
        if ch == ";":
            return ";"
        if ch == "^":
            return "^"
        if ch == ">":
            if i + 1 < n and command[i + 1] == ">":
                return ">>"
            return ">"
        if ch == "<":
            if i + 1 < n and command[i + 1] == "<":
                return "<<"
            return "<"
        i += 1

    return None


def _detect_batch_arg_injection(argv: Sequence[str]) -> Optional[str]:
    """
    Cooperative guardrail: reject cmd.exe metacharacters and delayed-expansion (!VAR!)
    in arguments when invoking a .bat/.cmd script or batch context.
    """
    if not argv:
        return None
    exe_lower = str(argv[0]).strip().lower()
    is_batch_ctx = exe_lower.endswith((".cmd", ".bat")) or _normalize_exe_name(argv[0]) == "cmd"
    if not is_batch_ctx:
        return None
    for arg in argv[1:]:
        s_arg = str(arg)
        for meta in _WIN_BATCH_METACHARS:
            if meta in s_arg:
                return "\\n" if meta == "\n" else ("\\r" if meta == "\r" else meta)
        delayed = _WIN_BATCH_DELAYED_EXPANSION_RE.search(s_arg)
        if delayed:
            return delayed.group(0)
    return None


def _truncate_prune_line(line: str, max_chars: int = MAX_PRUNE_LINE_CHARS) -> str:
    """Cap a single command output line so minified single-line blobs cannot flood context."""
    body = line.rstrip("\r\n")
    if len(body) > max_chars:
        omitted = len(body) - max_chars
        return f"{body[:max_chars]}… [{omitted:,} chars truncated]"
    return body


def _enforce_output_budget(
    text: str,
    max_chars: int,
    max_bytes: int,
    hint: str = "",
) -> str:
    """Enforce a hard character and UTF-8 byte ceiling on any tool output."""
    capped = text
    was_capped = False
    if len(capped) > max_chars:
        capped = capped[:max_chars]
        was_capped = True
    encoded = capped.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        capped = encoded[:max_bytes].decode("utf-8", errors="ignore")
        was_capped = True
    if was_capped:
        suffix = f"\n... [Output capped at {max_bytes // 1024} KB budget{f' — {hint}' if hint else ''}]"
        return capped.rstrip() + suffix
    return capped


def _is_sensitive_git_pathspec(token: str) -> bool:
    """
    Cooperative guardrail: return True if a git pathspec or glob obviously targets
    secret/credential files (e.g., *.env, .env*, *secret*, *credential*, *.pem, *.key, id_rsa*).
    """
    spec = token.strip().strip("\"'")
    if not spec:
        return False

    # Strip git pathspec magic prefixes like :(glob), :(icase,top), :/
    spec = re.sub(r"^:\([^)]*\)", "", spec)
    if spec.startswith(":/"):
        spec = spec[2:]
    if not spec:
        return False

    if _is_sensitive_path(Path(spec)):
        return True

    has_glob = any(ch in spec for ch in ("*", "?", "["))
    if not has_glob:
        return False

    segments = [seg.lower() for seg in spec.replace("\\", "/").split("/") if seg and seg != "."]
    for seg in segments:
        if seg == ".env.example":
            continue
        if seg in _SENSITIVE_GLOB_DIRS:
            return True
        if ".env" in seg or "secret" in seg or "credential" in seg:
            return True
        if any(seg.endswith(ext) or (ext + "*") in seg or (ext + "?") in seg for ext in _SENSITIVE_GLOB_EXTENSIONS):
            return True
        if any(seg.startswith(prefix) for prefix in _SENSITIVE_GLOB_PREFIXES):
            return True

    return False


def _check_command_secret_or_boundary_leak(argv: Sequence[str], target_cwd: str) -> Optional[str]:
    """
    Cooperative guardrail (not a hard OS sandbox) for bouncer_run:
    rejects obvious CLI shortcuts targeting denied secret files, shell sub-invocations
    (`cmd /c`, `cmd /k`), `git grep --no-index`, sensitive git pathspec globs,
    and parent-directory traversal (`../` / `..\\`) in non-git command arguments.
    Returns an access-denied message string if blocked, else None.
    """
    if not argv:
        return None

    exe = _normalize_exe_name(argv[0])
    args = [str(a) for a in argv[1:]]

    # 0. Reject Windows shell sub-invocations (`cmd /c`, `cmd /k`, `cmd.exe /c`, etc.)
    if exe == "cmd":
        for tok in args:
            low = tok.strip().lower()
            if low in ("/c", "/k") or low.startswith(("/c", "/k")):
                return (
                    f"Access denied: shell sub-invocation 'cmd {tok.strip()}' is blocked by "
                    "bouncer_run cooperative guardrails; run directly in the native terminal."
                )

    # 1. Special git flag & operand validation (-C, --git-dir, --work-tree, --no-index, HEAD:<secret>, globs)
    if exe == "git":
        has_no_index = False
        after_double_dash = False
        idx = 0
        no_index_operands: List[str] = []
        git_subcmd: Optional[str] = None

        while idx < len(args):
            tok = args[idx]
            if after_double_dash:
                no_index_operands.append(tok)
                if _is_sensitive_git_pathspec(tok):
                    return f"Access denied: sensitive pathspec '{tok}' is blocked"
                idx += 1
                continue

            if tok == "--":
                after_double_dash = True
                idx += 1
                continue

            if tok in ("-C", "--git-dir", "--work-tree") and idx + 1 < len(args):
                dir_target = args[idx + 1]
                try:
                    validate_workspace_path(dir_target, cwd=target_cwd, allow_cache=False)
                except (PermissionError, ValueError) as exc:
                    return str(exc)
                idx += 2
                continue

            if tok.startswith(("--git-dir=", "--work-tree=")):
                dir_target = tok.split("=", 1)[1]
                try:
                    validate_workspace_path(dir_target, cwd=target_cwd, allow_cache=False)
                except (PermissionError, ValueError) as exc:
                    return str(exc)
                idx += 1
                continue

            if tok == "-c" and idx + 1 < len(args):
                idx += 2
                continue

            if tok == "--no-index" or tok.startswith("--no-index="):
                has_no_index = True
                idx += 1
                continue

            if tok.startswith("--output="):
                out_target = tok.split("=", 1)[1]
                if _is_sensitive_path(Path(out_target)):
                    return f"Access denied: sensitive path '{out_target}' is blocked"
                idx += 1
                continue

            if not tok.startswith("-"):
                if git_subcmd is None:
                    git_subcmd = tok.lower()
                else:
                    no_index_operands.append(tok)
                    # Check <rev>:<path> specs like HEAD:.env or main:config/secrets.yaml
                    if ":" in tok and not re.match(r"^[A-Za-z]:[/\\]", tok) and not tok.startswith(":("):
                        rev_path = tok.split(":", 1)[1]
                        if rev_path and (_is_sensitive_git_pathspec(rev_path) or _has_parent_traversal(rev_path)):
                            return f"Access denied: sensitive path '{tok}' is blocked"
                    if _is_sensitive_git_pathspec(tok):
                        return f"Access denied: sensitive pathspec '{tok}' is blocked"
            idx += 1

        if git_subcmd == "grep" and has_no_index:
            return (
                "Access denied: 'git grep --no-index' is blocked by bouncer_run cooperative "
                "guardrails (it searches outside git tracking and ignores .gitignore)."
            )

        if has_no_index:
            for operand in no_index_operands:
                if operand.strip().lower() in _NULL_DEVICE_NAMES:
                    continue
                try:
                    validate_workspace_path(operand, cwd=target_cwd, allow_cache=False)
                except (PermissionError, ValueError) as exc:
                    return str(exc)

    # 2. Universal argument check for denied secret filenames and non-git path traversal
    skip_next_inline_code = False
    inline_code_flags = {"-c", "/c", "-e", "--eval", "-command"}
    for tok in args:
        if skip_next_inline_code:
            skip_next_inline_code = False
            continue
        if tok.lower() in inline_code_flags:
            skip_next_inline_code = True
            continue
        candidates = [tok]
        if "=" in tok and tok.startswith("-"):
            candidates.append(tok.split("=", 1)[1])
        for cand in candidates:
            cleaned = cand.strip().strip("\"'")
            if not cleaned or "\n" in cleaned or ";" in cleaned:
                continue
            if exe != "git" and ("../" in cleaned or "..\\" in cleaned or _has_parent_traversal(cleaned)):
                return f"Access denied: parent path traversal '{cleaned}' is blocked"
            if _is_sensitive_path(Path(cleaned)):
                return f"Access denied: sensitive path '{cleaned}' is blocked"

    return None


def _truncate_peek_line(line: str, max_chars: int = MAX_PEEK_LINE_CHARS) -> str:
    """Cap a single rendered peek line to max_chars so minified lines don't blow context."""
    body = line.rstrip("\r\n")
    if len(body) > max_chars:
        return body[:max_chars] + "… [truncated]\n"
    return body + "\n"


def _compile_grep_pattern(grep: str) -> re.Pattern:
    """Compile grep regex case-insensitively, falling back to literal match on invalid regex."""
    try:
        return re.compile(grep, re.IGNORECASE)
    except re.error as exc:
        logger.warning("Invalid grep regex %r (%s); falling back to literal match", grep, exc)
        return re.compile(re.escape(grep), re.IGNORECASE)

_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1")
_PYTHON_EXE_RE = re.compile(r"^python3?(?:\.\d+)?$")
_DIRECT_TEST_RUNNERS = {"pytest", "py.test", "jest", "vitest"}

_TEST_SUMMARY_PATTERNS = (
    # pytest: === 12 passed in 0.42s === / 5 passed, 1 skipped in 1.2s
    re.compile(r"^\s*=*\s*\d+\s+passed(?:,\s+\d+\s+\w+)*\s+in\s+[0-9.]+\s*s\b.*=*\s*$"),
    re.compile(r"^\s*={3,}.*\b\d+\s+passed\b.*={3,}\s*$"),
    # unittest: Ran 14 tests in 0.012s
    re.compile(r"^\s*Ran\s+\d+\s+tests?\s+in\s+[0-9.]+\s*s\s*$"),
    # jest: Tests: 5 passed, 5 total
    re.compile(r"^\s*Tests:\s+.*\b\d+\s+passed,\s+\d+\s+total\s*$"),
    # vitest: Tests  12 passed (12)
    re.compile(r"^\s*Tests\s+\d+\s+passed\s+\(\d+\)\s*$"),
    # cargo test: test result: ok. 12 passed; 0 failed; ...
    re.compile(r"^\s*test result:\s+ok\.\s+\d+\s+passed;\s+\d+\s+failed\b"),
    # go test: ok  \tpkg/path\t0.123s  OR  ok  \tpkg/path\t(cached)
    re.compile(r"^ok\s+\S+\s+(?:[0-9.]+s|\(cached\))\s*$"),
    # maven: [INFO] Tests run: 10, Failures: 0, Errors: 0, Skipped: 0
    re.compile(r"^(?:\[INFO\]\s+)?Tests run:\s+\d+,\s+Failures:\s+0,\s+Errors:\s+0\b"),
    # gradle: BUILD SUCCESSFUL in 2s
    re.compile(r"^BUILD SUCCESSFUL in\s+[0-9.]+\s*(?:ms|s|m)\b"),
)


def _split_windows_command_to_argv(text: str) -> List[str]:
    """
    Split a Windows command string into argv tokens preserving:
    - Quoted option values with spaces as single tokens (e.g. --format="%H %s", --output="my dir/out.txt")
    - Mixed single and double quotes (single quotes inside double quotes and vice versa)
    - Literal Windows backslash paths (e.g. C:\\Users\\name\\my dir\\file.txt) with MSVCRT \\" escaping
    """
    args: List[str] = []
    buf: List[str] = []
    in_token = False
    in_double = False
    in_single = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if not in_double and not in_single:
            if ch.isspace():
                if in_token:
                    args.append("".join(buf))
                    buf = []
                    in_token = False
                i += 1
                continue
            if ch == '"':
                in_double = True
                in_token = True
                i += 1
                continue
            if ch == "'":
                in_single = True
                in_token = True
                i += 1
                continue
            if ch == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                bs_count = j - i
                if j < n and text[j] == '"':
                    buf.append("\\" * (bs_count // 2))
                    if bs_count % 2 == 1:
                        buf.append('"')
                        in_token = True
                        i = j + 1
                    else:
                        in_token = True
                        i = j
                else:
                    buf.append("\\" * bs_count)
                    in_token = True
                    i = j
                continue
            buf.append(ch)
            in_token = True
            i += 1
        elif in_double:
            if ch == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                bs_count = j - i
                if j < n and text[j] == '"':
                    buf.append("\\" * (bs_count // 2))
                    if bs_count % 2 == 1:
                        buf.append('"')
                        i = j + 1
                    else:
                        in_double = False
                        i = j + 1
                else:
                    buf.append("\\" * bs_count)
                    i = j
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            buf.append(ch)
            i += 1
        else:
            if ch == "'":
                in_single = False
                i += 1
                continue
            buf.append(ch)
            i += 1

    if in_double or in_single:
        raise ValueError("No closing quotation")

    if in_token:
        args.append("".join(buf))

    return args


def _split_command_to_argv(command: Union[str, Sequence[str]]) -> List[str]:
    """Convert a command string or argv sequence into an argv list for shell=False execution."""
    if isinstance(command, (list, tuple)):
        return [str(a) for a in command]
    if isinstance(command, Sequence) and not isinstance(command, (str, bytes)):
        return [str(a) for a in command]
    if not isinstance(command, str):
        return [str(command)]

    text = command.strip()
    if not text:
        return []

    if os.name != "nt":
        return shlex.split(text, posix=True)

    return _split_windows_command_to_argv(text)


def _split_backslash_preserving_argv(text: str) -> List[str]:
    """
    Split a command string while preserving literal backslashes so cooperative guardrails
    on POSIX still detect Windows-style `C:\\...\\cmd.exe` and `..\\` traversal tokens
    that `shlex.split(..., posix=True)` would otherwise strip.
    """
    stripped = text.strip()
    if not stripped:
        return []
    try:
        return _split_windows_command_to_argv(stripped)
    except ValueError:
        try:
            escaped = re.sub(r'\\(?=[^\s"\'\\])', r"\\\\", stripped)
            return shlex.split(escaped, posix=True)
        except ValueError:
            return stripped.split()


def _normalize_exe_name(token: str) -> str:
    """Return lowercased executable basename (across / and \\) with Windows script/exe extensions stripped."""
    cleaned = str(token).strip().strip("\"'").replace("\\", "/")
    name = cleaned.rsplit("/", 1)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_test_runner_command(argv_or_cmd: Union[str, Sequence[str]]) -> bool:
    """Return True if the command invokes a recognized test runner."""
    try:
        argv = _split_command_to_argv(argv_or_cmd) if isinstance(argv_or_cmd, str) else [str(a) for a in argv_or_cmd]
    except ValueError as exc:
        logger.warning("Failed to parse command for test runner detection: %s", exc)
        return False

    if not argv:
        return False

    exe = _normalize_exe_name(argv[0])
    rest = [a.lower() for a in argv[1:]]

    if exe in _DIRECT_TEST_RUNNERS:
        return True

    if exe == "cargo":
        for arg in rest:
            if arg.startswith("-") or arg.startswith("+"):
                continue
            return arg == "test"
        return False

    if exe == "go":
        for arg in rest:
            if arg.startswith("-"):
                continue
            return arg == "test"
        return False

    if exe in ("mvn", "mvnw"):
        non_flags = [a for a in rest if not a.startswith("-")]
        return any(
            a in ("test", "verify", "integration-test") or a.endswith(":test")
            for a in non_flags
        )

    if exe in ("gradle", "gradlew"):
        non_flags = [a for a in rest if not a.startswith("-")]
        for arg in non_flags:
            task = arg.split(":")[-1]
            if task in ("test", "check") or task.startswith("test"):
                return True
        return False

    if exe == "py" or _PYTHON_EXE_RE.match(exe):
        i = 0
        while i < len(rest):
            arg = rest[i]
            if arg == "-c":
                return False
            if arg == "-m":
                return (i + 1 < len(rest)) and (rest[i + 1] in ("pytest", "unittest"))
            if arg in ("-mpytest", "-munittest"):
                return True
            if not arg.startswith("-"):
                return False
            i += 1
        return False

    if exe in ("npm", "pnpm", "yarn"):
        non_flags = [a for a in rest if not a.startswith("-")]
        if not non_flags:
            return False
        if non_flags[0] in ("test", "t", "vitest", "jest"):
            return True
        if non_flags[0] == "run" and len(non_flags) >= 2:
            target = non_flags[1]
            return target in ("test", "vitest", "jest") or target.startswith("test:")
        return False

    if exe == "npx":
        non_flags = [a for a in rest if not a.startswith("-")]
        return bool(non_flags) and non_flags[0] in ("jest", "vitest")

    return False


def get_workspace_root(cwd: Optional[str] = None) -> Path:
    """Resolves and validates workspace root strictly inside a recognized project root."""
    return resolve_workspace_root(cwd=cwd)


def get_bouncer_dirs(workspace_root: Optional[Path] = None) -> Tuple[Path, Path, Path]:
    """Returns (bouncer_dir, log_dir, cache_dir) using opt-in project dir or external state dir."""
    bouncer_dir = get_tokenbouncer_dir(str(workspace_root) if workspace_root is not None else None)
    log_dir = bouncer_dir / "logs"
    cache_dir = bouncer_dir / "cache"

    bouncer_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    gitignore_path = bouncer_dir / ".gitignore"
    if not gitignore_path.exists():
        try:
            gitignore_path.write_text("# TokenBouncer Cache\nlogs/\ncache/\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("Failed to create %s: %s", gitignore_path, exc)

    return bouncer_dir, log_dir, cache_dir


def _maintain_ring_buffer(cache_dir: Path, max_files: int = MAX_CACHE_FILES) -> None:
    """Ensures cache directory never exceeds max_files by evicting oldest logs."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        log_files = []
        for entry in os.scandir(cache_dir):
            if entry.is_file() and entry.name.endswith(".log"):
                log_files.append((entry.stat().st_mtime, entry.path))

        if len(log_files) > max_files:
            log_files.sort(key=lambda x: x[0])
            to_remove = len(log_files) - max_files
            for i in range(to_remove):
                try:
                    os.remove(log_files[i][1])
                except OSError as exc:
                    logger.warning("Failed to evict old cache file %s: %s", log_files[i][1], exc)
    except Exception as exc:
        logger.warning("Failed to maintain cache ring buffer in %s: %s", cache_dir, exc)


def cache_command_output(
    command: str,
    raw_output: str,
    exit_code: int = 0,
    cwd: Optional[str] = None,
) -> Tuple[str, Optional[Path]]:
    """
    Sanitize secrets and persist command output to the active TokenBouncer cache dir,
    maintain the ring buffer, and record the hash-to-path mapping in StateDB. Strictly fail-open.
    """
    sanitized_cmd = sanitize_secrets(command)
    sanitized_output = sanitize_secrets(raw_output)

    state_db = _get_state_db(cwd)
    try:
        hash_id, _ = state_db.compute_error_hash(sanitized_cmd, sanitized_output)
    except Exception as exc:
        logger.warning("compute_error_hash failed, using sha256 fallback: %s", exc)
        hash_id = hashlib.sha256((sanitized_cmd + sanitized_output).encode("utf-8", errors="replace")).hexdigest()[:8]

    try:
        workspace_root = get_workspace_root(cwd)
    except (PermissionError, ValueError) as exc:
        logger.warning("Failed to resolve workspace root for cache_command_output (cwd=%r): %s", cwd, exc)
        return (hash_id, None)

    state_db = _get_state_db(str(workspace_root))
    cache_file: Optional[Path] = None

    try:
        _, log_dir, cache_dir = get_bouncer_dirs(workspace_root)
        target_file = cache_dir / f"{hash_id}.log"
        log_content = (
            f"=== TokenBouncer Log #{hash_id} [{datetime.now().isoformat()}] ===\n"
            f"Command: {sanitized_cmd}\n"
            f"Cwd: {workspace_root}\n"
            f"Exit Code: {exit_code}\n"
            f"=== RAW OUTPUT ===\n"
            f"{sanitized_output}\n"
        )
        target_file.write_text(log_content, encoding="utf-8", errors="replace")
        cache_file = target_file

        try:
            latest_file = log_dir / "latest.log"
            latest_file.write_text(log_content, encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning("Failed to update latest.log: %s", exc)

        _maintain_ring_buffer(cache_dir, MAX_CACHE_FILES)
    except OSError as exc:
        logger.warning("Failed to write cached log #%s: %s", hash_id, exc)
        cache_file = None
    except Exception as exc:
        logger.warning("Failed to write cached log #%s: %s", hash_id, exc)
        cache_file = None

    if cache_file is not None:
        try:
            state_db.record_cached_log(hash_id, str(cache_file.resolve()), sanitized_cmd)
        except Exception as exc:
            logger.warning("Failed to record cached log #%s in StateDB: %s", hash_id, exc)

    return (hash_id, cache_file)


def _coerce_timeout_stream(val: Any) -> str:
    """Safely convert TimeoutExpired.stdout / stderr (bytes | str | None) to UTF-8 text."""
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def run_command_pruned(
    command: Union[str, Sequence[str]],
    cwd: Optional[str] = None,
    timeout: Optional[int] = None,
    session_id: str = "main",
    check_cache_guard: bool = True,
) -> Tuple[str, int]:
    """
    Executes command safely with shell=False, enforces pre-execution 3-strike circuit breaker,
    stores raw output in content-addressed cache, and returns (pruned_output, exit_code).
    """
    try:
        workspace_root = get_workspace_root(cwd)
    except (PermissionError, ValueError) as exc:
        logger.warning("Blocked command execution outside project root (cwd=%r): %s", cwd, exc)
        return (f"🛡️ [Access Denied]: {exc}", 1)

    enclosing_root = _find_enclosing_project_root(workspace_root)
    stats_root = enclosing_root or workspace_root
    if cwd and enclosing_root is not None:
        set_session_project_root(enclosing_root)
    target_cwd = str(workspace_root)
    eff_timeout = timeout if timeout is not None else get_default_timeout()

    detected_op = detect_shell_operator(command)
    if detected_op is not None:
        return (
            f"❌ [Shell Operator Not Supported: '{detected_op}']\n"
            "bouncer_run executes single commands safely with shell=False and does not interpret "
            "shell chaining, pipes, redirection, or command substitution.\n"
            "Action: Split this into separate single bouncer_run calls, or run the shell pipeline "
            "directly in the native terminal/Bash tool.",
            2,
        )

    try:
        argv = _split_command_to_argv(command)
    except ValueError as exc:
        logger.warning("Failed to split command %r: %s", command, exc)
        return (f"❌ [Invalid Command Syntax]: {exc}", 1)

    if not argv:
        return ("❌ [Empty Command]", 1)

    display_cmd = command if isinstance(command, str) else subprocess.list2cmdline(argv)
    raw_argv = list(argv)
    guardrail_argvs: List[Sequence[str]] = []
    if isinstance(command, str) and "\\" in command:
        bs_argv = _split_backslash_preserving_argv(command)
        if bs_argv and list(bs_argv) != raw_argv:
            guardrail_argvs.append(bs_argv)

    resolved_exe = shutil.which(argv[0])
    if resolved_exe:
        argv[0] = resolved_exe
    guardrail_argvs.append(argv)

    for candidate_argv in guardrail_argvs:
        batch_op = _detect_batch_arg_injection(candidate_argv)
        if batch_op is not None:
            return (
                f"❌ [Shell Operator Not Supported: '{batch_op}']\n"
                "Windows .bat/.cmd scripts and batch contexts invoke cmd.exe under the hood and cannot safely receive "
                "shell metacharacters (&, |, <, >, ^, %, !VAR!, newlines) via bouncer_run.\n"
                "Action: Pass plain arguments without shell metacharacters, or run directly in the native terminal.",
                2,
            )

        leak_violation = _check_command_secret_or_boundary_leak(candidate_argv, target_cwd)
        if leak_violation is not None:
            logger.warning(
                "Blocked command targeting sensitive/escaping path (%r): %s",
                sanitize_secrets(display_cmd),
                leak_violation,
            )
            return (f"🛡️ [Access Denied]: {leak_violation}", 1)

    disabled = False
    try:
        disabled = is_tokenbouncer_disabled(display_cmd)
    except Exception as exc:
        logger.warning("Failed to check TokenBouncer disabled state: %s", exc)

    sanitized_cmd = sanitize_secrets(display_cmd)
    state_db = _get_state_db(target_cwd)
    pre_wt_hash: Optional[str] = None

    # Pre-execution 3-strike circuit breaker & Same-Error Thrash Guard (BEFORE spawning child process)
    if not disabled:
        cb_state: Dict[str, Any] = {
            "strikes": 0,
            "same_error_strikes": 0,
            "same_error_edits": 0,
            "hash_id": None,
            "error_snippet": None,
            "worktree_hash": None,
            "worktree_changed": False,
            "should_block": False,
            "block_reason": None,
        }
        try:
            cb_state = state_db.get_circuit_breaker_state(
                sanitized_cmd, session_id=session_id, cwd=target_cwd
            )
            if isinstance(cb_state.get("worktree_hash"), str):
                pre_wt_hash = cb_state["worktree_hash"]
        except Exception as exc:
            logger.warning("Failed to query circuit breaker state for %r: %s", sanitized_cmd, exc)

        if cb_state.get("should_block"):
            prev_hash = cb_state.get("hash_id")
            prev_snip = cb_state.get("error_snippet")
            block_reason = cb_state.get("block_reason")
            hash_ref = f"#{prev_hash}" if prev_hash else "#unknown"
            receipt = ""
            try:
                receipt = GLOBAL_METER.record(
                    0, 150, tool="bouncer_run", target=sanitized_cmd, cwd=str(stats_root), blocked_loop=True
                ).get("receipt", "")
                hud_pill = GLOBAL_METER.format_hud_pill(turn_saved_tokens=0, strikes=3)
                emit_hud_pill(hud_pill)
            except Exception as exc:
                logger.warning("Failed to emit circuit breaker telemetry: %s", exc)

            if block_reason == "thrash":
                same_count = int(cb_state.get("same_error_strikes", 3))
                edit_count = int(cb_state.get("same_error_edits", 1))
                halt_lines = [
                    f"🚨 [CIRCUIT BREAKER TRIPPED: Same-error thrash blocked before Attempt {same_count + 1} (prior error {hash_ref})]",
                    f"Your edits did not change this failure ({same_count} consecutive identical errors across {edit_count} edit(s)).",
                    "Execution halted before spawning child process. Stop editing blindly and inspect the cached error log via:",
                    f'bouncer_peek("{hash_ref}")',
                ]
            else:
                halt_lines = [
                    f"🚨 [CIRCUIT BREAKER TRIPPED: Command blocked on Strike 3 (prior error {hash_ref})]",
                    "Execution halted before spawning child process to protect token budget and prevent loops.",
                    "Action Required: Stop re-running this command blindly. Inspect root cause via:",
                    f'bouncer_peek("{hash_ref}")',
                ]
            if prev_snip:
                halt_lines.append(f"\nLast recorded error snippet:\n{sanitize_secrets(str(prev_snip))[:300]}")
            if receipt:
                halt_lines.append(f"\n{receipt}")
            return ("\n".join(halt_lines), 1)

    # Execute child process with shell=False and stdin=DEVNULL so child can never hijack MCP JSON-RPC stdin
    timed_out = False
    try:
        proc = subprocess.run(
            argv,
            cwd=target_cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout,
        )
        raw_stdout = proc.stdout or ""
        raw_stderr = proc.stderr or ""
        exit_code = proc.returncode
    except FileNotFoundError:
        return (f"❌ [Command Not Found]: {argv[0]}", 127)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        raw_stdout = _coerce_timeout_stream(exc.stdout)
        raw_stderr = _coerce_timeout_stream(exc.stderr)
        exit_code = 124
    except Exception as exc:
        logger.warning("Subprocess execution failed for %r: %s", display_cmd, exc)
        return (f"❌ [Command Execution Error]: {exc}", 1)

    raw_combined_output = raw_stdout + (("\n" + raw_stderr) if raw_stderr else "")

    if disabled:
        if timed_out:
            prefix = f"⏱️ [Command Timed Out after {eff_timeout}s]: {display_cmd}"
            return (f"{prefix}\n{raw_combined_output}".strip(), 124)
        return (raw_combined_output, exit_code)

    combined_raw = (raw_stdout + ("\n--- STDERR ---\n" + raw_stderr if raw_stderr else "")).strip()
    if timed_out:
        timeout_banner = f"[TIMEOUT after {eff_timeout}s]"
        combined_raw = f"{combined_raw}\n{timeout_banner}".strip() if combined_raw else timeout_banner

    sanitized_cmd = sanitize_secrets(display_cmd)
    sanitized_raw = sanitize_secrets(combined_raw)
    raw_char_count = len(sanitized_raw)

    # Strict fail-open caching (sanitized before hitting disk), circuit breaker recording, telemetry, and metering
    hash_id, cache_file = cache_command_output(
        sanitized_cmd,
        sanitized_raw,
        exit_code=exit_code,
        cwd=target_cwd,
    )

    if cache_file is not None:
        if cache_file.is_relative_to(workspace_root):
            display_path = str(cache_file.relative_to(workspace_root)).replace("\\", "/")
        else:
            display_path = str(cache_file).replace("\\", "/")
    else:
        display_path = "(cache unavailable)"

    strikes = 0
    same_error_strikes = 0
    same_error_edits = 0
    try:
        attempt_state = state_db.record_command_attempt_state(
            sanitized_cmd,
            exit_code,
            sanitized_raw,
            session_id=session_id,
            cwd=target_cwd,
            pre_worktree_hash=pre_wt_hash,
        )
        strikes = int(attempt_state.get("strikes", 0))
        same_error_strikes = int(attempt_state.get("same_error_strikes", 0))
        same_error_edits = int(attempt_state.get("same_error_edits", 0))
    except Exception as exc:
        logger.warning("Failed to record command attempt in StateDB: %s", exc)

    try:
        state_db.record_execution_telemetry(
            sanitized_cmd, exit_code, sanitized_raw[:500], session_id=session_id
        )
    except Exception as exc:
        logger.warning("Failed to record execution telemetry in StateDB: %s", exc)

    pruned_body = _prune_output(sanitized_raw, exit_code, sanitized_cmd, hash_id, argv=argv)
    if timed_out:
        pruned_body = f"⏱️ [Command Timed Out after {eff_timeout}s]: {sanitized_cmd}\n{pruned_body}"
    chars_out = len(pruned_body)

    guard_suffix = ""
    if check_cache_guard:
        try:
            added_tokens = max(1, len(pruned_body) // 4)
            guard_msg = state_db.record_turn_and_check_guard(
                session_id,
                added_tokens=added_tokens,
                cwd=target_cwd,
            )
            if guard_msg:
                guard_suffix = f"\n\n{guard_msg}"
        except Exception as exc:
            logger.warning(
                "Failed to run cache/turn guard in run_command_pruned (session=%s): %s",
                session_id,
                exc,
            )

    receipt = ""
    try:
        meter_stat = GLOBAL_METER.record(
            raw_char_count, chars_out, tool="bouncer_run", target=display_cmd, cwd=str(stats_root)
        )
        receipt = meter_stat.get("receipt", "")
        hud_pill = GLOBAL_METER.format_hud_pill(
            turn_saved_tokens=meter_stat.get("turn_saved_tokens", 0),
            strikes=max(strikes, same_error_strikes),
        )
        emit_hud_pill(hud_pill)
    except Exception as exc:
        logger.warning("Failed to record meter/HUD telemetry: %s", exc)

    breaker_alert = ""
    if strikes == 2:
        breaker_alert = (
            "⚠️ [TokenBouncer Warning: Identical error signature repeated (2/3 strikes). "
            "Next untouched repeat trips the Circuit Breaker. Edit code to fix or inspect root cause.]\n\n"
        )
    elif same_error_strikes >= 3 and same_error_edits >= 1:
        breaker_alert = (
            "⚠️ [TokenBouncer Warning: Your edits did not change the error signature (3/3 thrash strikes). "
            "Next attempt will be halted by Thrash Guard. Inspect the cached error log first.]\n\n"
        )
    elif same_error_strikes == 2 and same_error_edits >= 1:
        breaker_alert = (
            "⚠️ [TokenBouncer Warning: Your edit did not change the error signature (2/3 thrash strikes). "
            "One more new edit is allowed before Thrash Guard halts.]\n\n"
        )

    footer_parts = []
    if receipt:
        footer_parts.append(receipt)
    footer_parts.append(f"[Cached: #{hash_id} | Path: {display_path}]")
    footer = "\n".join(footer_parts)

    return (f"{breaker_alert}{pruned_body}\n\n{footer}{guard_suffix}", exit_code)


def _prune_output(
    raw_text: str,
    exit_code: int,
    command: str,
    hash_id: str,
    argv: Optional[Sequence[str]] = None,
) -> str:
    """
    Applies deterministic pruning rules with strict per-line and total byte/char caps:
    - If exit_code == 0 and command is a test runner with a recognized summary: return summary + #hash.
    - If exit_code == 0 otherwise: return full output up to 150 lines, or head(50) + tail(50) + #hash,
      with every line capped to MAX_PRUNE_LINE_CHARS and total output capped to MAX_PRUNED_OUTPUT_BYTES.
    - If exit_code != 0: extract pytest assertions (`>`, `assert`, `E   `), core traceback frames,
      or relevant error lines + #hash hint.
    """
    all_lines = [_truncate_prune_line(line) for line in raw_text.splitlines()]
    non_empty_lines = [line for line in all_lines if line.strip()]
    budget_hint = f'call bouncer_peek("#{hash_id}") for full log'

    if exit_code == 0:
        cmd_for_check: Union[str, Sequence[str]] = argv if argv is not None else command
        if is_test_runner_command(cmd_for_check):
            test_summary = _find_test_summary(non_empty_lines, argv=argv)
            if test_summary:
                out = f"✅ [Command Succeeded: exit 0 | #{hash_id}]\n{_truncate_prune_line(test_summary)}"
                return _enforce_output_budget(out, MAX_PRUNED_OUTPUT_CHARS, MAX_PRUNED_OUTPUT_BYTES, budget_hint)

        if len(all_lines) <= 150:
            if not all_lines:
                return "✅ [Command Succeeded: exit 0]"
            out = "✅ [Command Succeeded: exit 0]\n" + "\n".join(all_lines)
            return _enforce_output_budget(out, MAX_PRUNED_OUTPUT_CHARS, MAX_PRUNED_OUTPUT_BYTES, budget_hint)

        omitted = len(all_lines) - 100
        head = "\n".join(all_lines[:50])
        tail = "\n".join(all_lines[-50:])
        out = (
            f"✅ [Command Succeeded: exit 0 | {len(all_lines)} lines total]\n"
            f"{head}\n"
            f'... [{omitted} lines omitted — inspect full output via bouncer_peek("#{hash_id}")] ...\n'
            f"{tail}"
        )
        return _enforce_output_budget(out, MAX_PRUNED_OUTPUT_CHARS, MAX_PRUNED_OUTPUT_BYTES, budget_hint)

    failing_context = _extract_failing_context(non_empty_lines) if non_empty_lines else "(no output)"
    out = (
        f"❌ [Command Failed: exit {exit_code}]\n"
        f"=== Extracted Error / Relevant Lines ===\n"
        f"{failing_context}\n\n"
        f'💡 [Need full context? Call bouncer_peek("#{hash_id}") or bouncer_peek("#{hash_id}", grep="...")]'
    )
    return _enforce_output_budget(out, MAX_PRUNED_OUTPUT_CHARS, MAX_PRUNED_OUTPUT_BYTES, budget_hint)


def _find_test_summary(lines: Sequence[str], argv: Optional[Sequence[str]] = None) -> str:
    """Detects strictly anchored test pass summaries (pytest, unittest, jest, vitest, cargo, go, mvn, gradle)."""
    _ = argv
    for line in reversed(lines):
        if any(pat.search(line) for pat in _TEST_SUMMARY_PATTERNS):
            normalized = re.sub(
                r"\bin\s+[0-9.]+\s*(?:s|seconds|ms|m)\b",
                "in <duration>",
                line,
                flags=re.IGNORECASE,
            )
            normalized = re.sub(
                r"\[[0-9.]+\s*(?:s|seconds|ms)\]",
                "[<duration>]",
                normalized,
                flags=re.IGNORECASE,
            )
            normalized = re.sub(r"\s+[0-9.]+s\s*$", " <duration>", normalized)
            return normalized
    return ""


_PYTEST_FAILURES_BANNER_RE = re.compile(r"^={3,}\s*(?:FAILURES|ERRORS)\s*={3,}$")
_PYTEST_SHORT_SUMMARY_RE = re.compile(r"^={3,}\s*short test summary info\s*={3,}$", re.IGNORECASE)
_PYTEST_CAPTURED_BANNER_RE = re.compile(r"^-{3,}\s*Captured\s+.+-{3,}$")
_PYTEST_TEST_HEADER_RE = re.compile(r"^_{3,}\s+.+\s+_{3,}$")
_PYTEST_FINAL_BAR_RE = re.compile(r"^={3,}.*\b(?:failed|errors?)\b.*={3,}$", re.IGNORECASE)
_CHAINED_EXCEPTION_CONNECTOR_RE = re.compile(
    r"^(?:The above exception was the direct cause of the following exception:|"
    r"During handling of the above exception, another exception occurred:)$"
)
_TRACEBACK_FRAME_RE = re.compile(
    r'^(?:\s*File\s+"[^"]+",\s+line\s+\d+|\S+\.py:\d+:\s*\S*)'
)


def _prune_single_traceback_block(block: Sequence[str], max_lines: int = 24) -> List[str]:
    """Prune one Python traceback block while preserving header, entry frames, raising frame, and exception message."""
    items = list(block)
    if len(items) <= max_lines:
        return items
    head_keep = max(4, max_lines // 3)
    tail_keep = max(8, max_lines - head_keep - 1)
    return items[:head_keep] + ["... [intermediate frames omitted] ..."] + items[-tail_keep:]


def _extract_chained_tracebacks(lines: Sequence[str], traceback_indices: Sequence[int]) -> str:
    """
    Preserve the full cause chain across chained Python exceptions
    (`raise ... from e`, `The above exception was the direct cause...`,
    `During handling of the above exception...`), never dropping the root cause.
    """
    first_tb = traceback_indices[0]
    full_slice = list(lines[first_tb:])
    if len(full_slice) <= 60:
        return "\n".join(full_slice)

    # Split into individual traceback blocks bounded by each `Traceback (most recent call last):`
    blocks: List[List[str]] = []
    for idx_pos, start_idx in enumerate(traceback_indices):
        end_idx = traceback_indices[idx_pos + 1] if idx_pos + 1 < len(traceback_indices) else len(lines)
        blocks.append(list(lines[start_idx:end_idx]))

    if len(blocks) == 1:
        return "\n".join(_prune_single_traceback_block(blocks[0], max_lines=36))

    # Keep root cause (block 0) and outer exception (block -1), plus intermediate causes when <= 4 total
    selected_blocks: List[List[str]] = []
    if len(blocks) <= 4:
        selected_blocks = blocks
    else:
        selected_blocks = [
            blocks[0],
            [f"... [{len(blocks) - 3} intermediate chained exception(s) omitted] ..."],
            blocks[-2],
            blocks[-1],
        ]

    per_block_budget = max(12, 56 // max(1, len(selected_blocks)))
    rendered: List[str] = []
    for blk in selected_blocks:
        if len(blk) == 1 and blk[0].startswith("... ["):
            rendered.extend(blk)
            continue
        # Keep any trailing chain connector line attached outside truncation
        connector_lines: List[str] = []
        body = list(blk)
        while body and _CHAINED_EXCEPTION_CONNECTOR_RE.match(body[-1].strip()):
            connector_lines.insert(0, body.pop())
        rendered.extend(_prune_single_traceback_block(body, max_lines=per_block_budget))
        rendered.extend(connector_lines)

    return "\n".join(rendered)


def _prune_pytest_test_section(section_lines: Sequence[str], max_lines: int) -> List[str]:
    """
    Prune a single pytest test failure section (`___ test_x ___` ...),
    truncating verbose captured stdout/frames first while preserving the header,
    chained exception connectors, `>` / `assert` lines, and `E   ` exception lines.
    """
    if not section_lines:
        return []
    header = section_lines[0]
    body = list(section_lines[1:])

    filtered: List[str] = []
    in_captured = False
    captured_kept = 0
    for idx, line in enumerate(body):
        stripped = line.strip()
        if _PYTEST_CAPTURED_BANNER_RE.match(stripped):
            in_captured = True
            captured_kept = 0
            filtered.append(line)
            continue
        if in_captured:
            if captured_kept < 2:
                filtered.append(line)
                captured_kept += 1
            elif captured_kept == 2:
                filtered.append("... [captured output truncated] ...")
                captured_kept += 1
            continue
        if (
            line.startswith(("E   ", "E\t", ">   ", ">\t", "> "))
            or "assert " in stripped
            or "AssertionError" in stripped
            or "Traceback (most recent call last):" in stripped
            or _CHAINED_EXCEPTION_CONNECTOR_RE.match(stripped)
            or _TRACEBACK_FRAME_RE.match(line)
        ):
            if line.startswith((">   ", ">\t", "> ")) and idx > 0:
                prev_line = body[idx - 1]
                if prev_line not in filtered[-2:]:
                    filtered.append(prev_line)
            filtered.append(line)
        elif len(filtered) < max_lines:
            filtered.append(line)

    if len(filtered) + 1 <= max_lines:
        return [header] + filtered

    # Tighten to strictly high-signal lines (chain connectors, E   , >   , assert, final frame)
    high_signal = [
        ln for ln in filtered
        if ln.startswith(("E   ", "E\t", ">   ", ">\t", "> "))
        or "assert " in ln
        or "AssertionError" in ln
        or _CHAINED_EXCEPTION_CONNECTOR_RE.match(ln.strip())
    ]
    if high_signal and len(high_signal) + 1 <= max_lines:
        return [header] + high_signal

    avail = max(2, max_lines - 1)
    source = high_signal if high_signal else filtered
    if len(source) <= avail:
        return [header] + source
    head_n = max(1, avail // 2)
    tail_n = max(1, avail - head_n - 1)
    return [header] + source[:head_n] + ["... [test failure body truncated] ..."] + source[-tail_n:]


def _extract_failing_context(lines: Sequence[str]) -> str:
    """
    Extracts pytest assertions (`> ...`, `assert`, `E   ...`), chained exception root causes,
    core traceback frames, and complete failure summaries without silently dropping middle failing tests.
    """
    if not lines:
        return "(no output)"

    # 1. Structured pytest FAILURES / ERRORS extraction
    banner_indices = [i for i, l in enumerate(lines) if _PYTEST_FAILURES_BANNER_RE.match(l.strip())]
    has_pytest_error_lines = any(l.startswith("E   ") or l.startswith(">   ") for l in lines)
    if banner_indices or has_pytest_error_lines:
        start_at = banner_indices[0] if banner_indices else 0
        summary_start = next(
            (i for i in range(start_at, len(lines)) if _PYTEST_SHORT_SUMMARY_RE.match(lines[i].strip())),
            None,
        )
        body_end = summary_start if summary_start is not None else len(lines)

        # Collect summary lines (ALL FAILED/ERROR lines + final summary bar) so NO failing test is ever silently dropped
        summary_lines: List[str] = []
        final_bars: List[str] = []
        failed_nodeid_lines: List[str] = []
        if summary_start is not None:
            for ln in lines[summary_start:]:
                st = ln.strip()
                if _PYTEST_SHORT_SUMMARY_RE.match(st):
                    continue
                if _PYTEST_FINAL_BAR_RE.match(st):
                    final_bars.append(ln)
                elif st.startswith(("FAILED ", "ERROR ")):
                    failed_nodeid_lines.append(ln)
                elif st:
                    summary_lines.append(ln)
        else:
            for ln in lines[start_at:]:
                st = ln.strip()
                if _PYTEST_FINAL_BAR_RE.match(st):
                    final_bars.append(ln)
                elif st.startswith(("FAILED ", "ERROR ")):
                    failed_nodeid_lines.append(ln)

        # Parse per-test sections (`___ test_name ___`) in the body
        body_lines = [
            ln for ln in lines[start_at:body_end]
            if not _PYTEST_FINAL_BAR_RE.match(ln.strip())
            and not ln.strip().startswith(("FAILED ", "ERROR "))
        ]
        test_header_positions = [
            i for i, ln in enumerate(body_lines) if _PYTEST_TEST_HEADER_RE.match(ln.strip())
        ]

        output_parts: List[str] = []
        if banner_indices:
            output_parts.append(lines[banner_indices[0]])

        if len(test_header_positions) > 1:
            # Multi-failure pytest output: preserve ALL failing tests by budgeting per-test bodies first
            sections: List[List[str]] = []
            for pos_idx, h_idx in enumerate(test_header_positions):
                nxt = test_header_positions[pos_idx + 1] if pos_idx + 1 < len(test_header_positions) else len(body_lines)
                sections.append(body_lines[h_idx:nxt])

            total_sections = len(sections)
            max_body_lines = 64
            if total_sections <= 12:
                per_test_budget = max(4, max_body_lines // total_sections)
                for sec in sections:
                    output_parts.extend(_prune_pytest_test_section(sec, max_lines=per_test_budget))
            else:
                # Show compact details for the first 8 failing tests and list ALL failing headers/nodeids below
                for sec in sections[:8]:
                    output_parts.extend(_prune_pytest_test_section(sec, max_lines=6))
                omitted_count = total_sections - 8
                output_parts.append(
                    f"... [truncated verbose bodies for {omitted_count} additional failing test(s) "
                    f"— all {total_sections} failing tests listed below] ..."
                )
                if not failed_nodeid_lines:
                    for sec in sections[8:]:
                        output_parts.append(sec[0])
        elif len(test_header_positions) == 1:
            sec = body_lines[test_header_positions[0]:]
            output_parts.extend(_prune_pytest_test_section(sec, max_lines=60))
        else:
            # No `___ test ___` headers (e.g. --tb=short or collection errors)
            kept_flat: List[str] = []
            in_captured = False
            captured_kept = 0
            for idx, line in enumerate(body_lines):
                stripped = line.strip()
                if _PYTEST_FAILURES_BANNER_RE.match(stripped):
                    continue
                if _PYTEST_CAPTURED_BANNER_RE.match(stripped):
                    in_captured = True
                    captured_kept = 0
                    kept_flat.append(line)
                    continue
                if in_captured:
                    if captured_kept < 3:
                        kept_flat.append(line)
                        captured_kept += 1
                    elif captured_kept == 3:
                        kept_flat.append("... [captured output truncated] ...")
                        captured_kept += 1
                    continue
                if (
                    line.startswith(("E   ", "E\t", ">   ", ">\t", "> "))
                    or "assert " in stripped
                    or "AssertionError" in stripped
                    or "Traceback (most recent call last):" in stripped
                    or _CHAINED_EXCEPTION_CONNECTOR_RE.match(stripped)
                    or _TRACEBACK_FRAME_RE.match(line)
                    or len(kept_flat) < 55
                ):
                    if line.startswith((">   ", ">\t", "> ")) and idx > 0:
                        prev_line = body_lines[idx - 1]
                        if prev_line not in kept_flat[-2:]:
                            kept_flat.append(prev_line)
                    kept_flat.append(line)
            if len(kept_flat) > 60:
                kept_flat = kept_flat[:35] + ["... [additional failure lines omitted] ..."] + kept_flat[-22:]
            output_parts.extend(kept_flat)

        # Always append the complete list of ALL failed/error nodeids + final bar
        if failed_nodeid_lines or summary_lines:
            output_parts.append(f"=== short test summary info ({len(failed_nodeid_lines)} failed/error) ===")
            output_parts.extend(failed_nodeid_lines)
            output_parts.extend(summary_lines[:10])
        elif len(test_header_positions) > 1:
            headers_clean = [body_lines[i].strip("_ ").strip() for i in test_header_positions]
            output_parts.append(f"=== failed tests ({len(headers_clean)} total) ===")
            output_parts.extend(f"FAILED {h}" for h in headers_clean)

        output_parts.extend(final_bars)

        if output_parts:
            return "\n".join(output_parts)

    # 2. Standard Python Traceback (preserve full chained exception cause chain from root cause!)
    traceback_indices = [i for i, l in enumerate(lines) if "Traceback (most recent call last):" in l]
    if traceback_indices:
        return _extract_chained_tracebacks(lines, traceback_indices)

    # 3. Generic test runner / compiler failure lines + tail
    failure_indices = [i for i, l in enumerate(lines) if "=== FAILURES ===" in l or "FAILED " in l]
    if failure_indices:
        idx = failure_indices[0]
        window = list(lines[max(0, idx - 2) : min(len(lines), idx + 30)])
        tail = [l for l in lines[-10:] if l not in window]
        return "\n".join(window + tail)

    return "\n".join(lines[-30:])


def _is_trusted_cache_log_path(log_path: Path) -> bool:
    """Return True iff log_path is a .log file inside a TokenBouncer cache directory."""
    try:
        resolved = log_path.resolve()
    except OSError:
        return False
    if resolved.suffix.lower() != ".log":
        return False
    parent = resolved.parent
    if parent.name.lower() != "cache":
        return False
    grandparent = parent.parent
    if grandparent.name == ".tokenbouncer":
        return True
    # External workspace cache: ~/.tokenbouncer/workspaces/<hash>/cache/<id>.log
    try:
        home_tb = (Path.home() / ".tokenbouncer").resolve()
        if resolved.is_relative_to(home_tb):
            return True
    except OSError:
        pass
    for env_name in ("TOKENBOUNCER_DIR", "TOKENBOUNCER_STATE_DIR"):
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            try:
                env_dir = Path(env_val).expanduser().resolve()
                if resolved.is_relative_to(env_dir):
                    return True
            except OSError:
                pass
    return False


def peek_target(
    target: str,
    grep: Optional[str] = None,
    lines: Optional[Union[List[int], List[List[int]], str, int]] = None,
    cwd: Optional[str] = None,
) -> str:
    """
    Bounded dual-purpose retrieval tool:
    1. If target is a cached log hash (#7f9a or 7f9a): returns log lines and resets circuit breaker.
    2. If target is a file path (src/auth.ts): validates workspace boundary and returns bounded lines.

    Hard-capped at 120 lines (single slice) or 180 lines across up to 4 slices.
    """
    clean_target = target.strip()
    raw_lines: List[str] = []
    source_label = ""
    stats_root: Optional[Path] = None

    hash_match = re.match(r"^#?([0-9a-fA-F]{6,16})$", clean_target)
    explicit_hash_ref = clean_target.startswith("#") and hash_match is not None

    validated_cwd: Optional[str] = None
    cwd_error: Optional[str] = None
    if cwd and cwd.strip():
        try:
            validated_cwd = str(resolve_workspace_root(cwd=cwd))
        except (PermissionError, ValueError) as exc:
            cwd_error = str(exc)
            if not hash_match:
                logger.warning("Blocked bouncer_peek with disallowed cwd %r: %s", cwd, exc)
                return f"🛡️ [Access Denied]: {exc}"

    # Check if target is a cached log hash (works cold even from cwd=~ / outside repo root)
    is_hash = False
    if hash_match:
        hash_val = hash_match.group(1).lower()
        candidate_paths: List[Path] = []
        hash_cwd = validated_cwd
        if hash_cwd is None and cwd_error is None:
            try:
                hash_cwd = str(resolve_workspace_root())
            except (PermissionError, ValueError) as exc:
                logger.debug("Workspace root unavailable during cold hash lookup #%s: %s", hash_val, exc)
                hash_cwd = None

        state_db = _get_state_db(hash_cwd)

        def _add_candidate(path_obj: Path) -> None:
            if path_obj not in candidate_paths:
                candidate_paths.append(path_obj)

        # 1. Cross-cwd lookup via workspace StateDB, GLOBAL_STATE_DB, and global ~/.tokenbouncer/state.db index
        for db_inst in (state_db, GLOBAL_STATE_DB):
            try:
                db_log_path = db_inst.get_cached_log_path(hash_val)
                if db_log_path:
                    _add_candidate(Path(db_log_path))
            except Exception as exc:
                logger.warning("Failed to query StateDB cached_logs for #%s: %s", hash_val, exc)

        try:
            home_db_path = (Path.home() / ".tokenbouncer" / "state.db").resolve()
            if home_db_path.is_file():
                home_log_path = StateDB(db_path=str(home_db_path)).get_cached_log_path(hash_val)
                if home_log_path:
                    _add_candidate(Path(home_log_path))
        except Exception as exc:
            logger.warning("Failed to query global home index for #%s: %s", hash_val, exc)

        # 2. Local, global, and external workspace cache directories as side-effect-free fallbacks
        fallback_dirs: List[Path] = []
        try:
            fallback_dirs.append(get_tokenbouncer_dir(hash_cwd) / "cache")
        except Exception:
            pass
        if hash_cwd is not None:
            fallback_dirs.append(Path(hash_cwd) / ".tokenbouncer" / "cache")
        try:
            home_tb = Path.home() / ".tokenbouncer"
            fallback_dirs.append(home_tb / "cache")
            ws_parent = home_tb / "workspaces"
            if ws_parent.is_dir():
                for ws_entry in ws_parent.iterdir():
                    if ws_entry.is_dir():
                        fallback_dirs.append(ws_entry / "cache")
        except OSError:
            pass

        for cache_dir in fallback_dirs:
            _add_candidate(cache_dir / f"{hash_val}.log")

        for log_candidate in candidate_paths:
            if log_candidate.is_file() and _is_trusted_cache_log_path(log_candidate):
                is_hash = True
                source_label = f"Log Cache #{hash_val}"
                owning_tb_dir = log_candidate.parent.parent
                if log_candidate.parent.name.lower() == "cache" and owning_tb_dir.name == ".tokenbouncer":
                    stats_root = owning_tb_dir.parent
                elif hash_cwd:
                    stats_root = Path(hash_cwd).resolve(strict=False)
                try:
                    raw_lines = log_candidate.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                except Exception as exc:
                    logger.warning("Failed to read cached log %s: %s", log_candidate, exc)
                    return f"❌ [TokenBouncer Peek Error: Failed to read cached log: {exc}]"
                # Reset circuit breaker in both active DB and the owning workspace's DB
                try:
                    state_db.reset_circuit_breaker(hash_id=hash_val, cwd=hash_cwd)
                except Exception as exc:
                    logger.warning("Failed to reset circuit breaker for #%s: %s", hash_val, exc)
                owning_db_file = owning_tb_dir / "state.db"
                if owning_db_file.is_file():
                    try:
                        if owning_db_file.resolve() != Path(state_db.db_path).resolve():
                            StateDB(db_path=str(owning_db_file)).reset_circuit_breaker(hash_id=hash_val)
                    except Exception as exc:
                        logger.warning("Failed to reset owning workspace circuit breaker for #%s: %s", hash_val, exc)
                break

    if not is_hash and explicit_hash_ref:
        return (
            f"❌ [TokenBouncer Peek: Log hash #{clean_target.lstrip('#')} not found in cache]\n"
            f"The log may have rolled off the 50-file ring buffer. Re-run the command to regenerate."
        )

    if not is_hash and cwd_error is not None:
        logger.warning("Blocked bouncer_peek with disallowed cwd %r: %s", cwd, cwd_error)
        return f"🛡️ [Access Denied]: {cwd_error}"

    # If not a hash, validate workspace path boundary before opening any file
    if not is_hash:
        try:
            resolved_path = validate_workspace_path(clean_target, cwd=validated_cwd or cwd, allow_cache=True)
        except (PermissionError, ValueError) as exc:
            logger.warning("Blocked bouncer_peek for %r (cwd=%r): %s", clean_target, cwd, exc)
            return f"🛡️ [Access Denied]: {exc}"

        if not resolved_path.is_file():
            if hash_match:
                return (
                    f"❌ [TokenBouncer Peek: Log hash #{clean_target.lstrip('#')} not found in cache]\n"
                    f"The log may have rolled off the 50-file ring buffer. Re-run the command to regenerate."
                )
            return f"❌ [TokenBouncer Peek: File not found: {clean_target}]"

        target_path = str(resolved_path)
        source_label = f"File: {resolved_path.name}"
        try:
            with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                raw_lines = f.readlines()
        except Exception as exc:
            logger.warning("Failed to read file %s: %s", target_path, exc)
            return f"❌ [TokenBouncer Peek Error: Failed to read file: {exc}]"

        try:
            stats_root = resolve_workspace_root(target_path=clean_target, cwd=validated_cwd or cwd)
        except (PermissionError, ValueError) as exc:
            logger.warning("Falling back to file parent for peek telemetry root (%s): %s", clean_target, exc)
            stats_root = resolved_path.parent

        try:
            st = os.stat(target_path)
            content_sample = "".join(raw_lines[:100]).encode("utf-8")
            h = hashlib.sha256(content_sample).hexdigest()[:16]
            read_db = _get_state_db(str(stats_root) if stats_root is not None else validated_cwd)
            read_db.record_read(target_path, st.st_mtime, h, f"peek {resolved_path.name}")
        except Exception as exc:
            logger.warning("Failed to record file read telemetry for %s: %s", target_path, exc)

    raw_text = "".join(raw_lines)
    raw_chars = len(raw_text)
    raw_bytes = len(raw_text.encode("utf-8", errors="replace"))
    resolved_file_key: Optional[str] = target_path if not is_hash else None

    def _finalize_peek_output(out_text: str) -> str:
        capped_out = _enforce_output_budget(
            out_text,
            MAX_PEEK_OUTPUT_CHARS,
            MAX_PEEK_OUTPUT_BYTES,
            "narrow your line range or grep",
        )
        if not (is_hash or clean_target.startswith("#")):
            try:
                out_chars = len(capped_out)
                out_bytes = len(capped_out.encode("utf-8", errors="replace"))
                GLOBAL_METER.record(
                    raw_chars,
                    out_chars,
                    tool="bouncer_peek",
                    target=clean_target,
                    bytes_in=raw_bytes,
                    bytes_out=out_bytes,
                    cwd=str(stats_root) if stats_root is not None else cwd,
                    file_key=resolved_file_key,
                )
            except Exception as exc:
                logger.warning("Failed to record bouncer_peek telemetry for %s: %s", clean_target, exc)
        return capped_out

    # Multi-slice support: [[start1, end1], [start2, end2], ...] (up to 4 slices, max 180 lines total)
    is_multi_slice = False
    slices: List[Tuple[int, int]] = []

    if lines is not None:
        if isinstance(lines, (list, tuple)) and len(lines) > 0 and isinstance(lines[0], (list, tuple)):
            is_multi_slice = True
            for item in lines[:4]:
                if len(item) >= 2:
                    slices.append((int(item[0]), int(item[1])))
                elif len(item) == 1:
                    slices.append((int(item[0]), int(item[0])))
        elif isinstance(lines, str) and ("," in lines or ";" in lines):
            parts = [p.strip() for p in re.split(r"[,;]", lines) if p.strip()]
            if len(parts) > 1:
                is_multi_slice = True
                for part in parts[:4]:
                    rm = re.match(r"^(\d+)(?:-(\d+))?$", part)
                    if rm:
                        s_v = int(rm.group(1))
                        e_v = int(rm.group(2)) if rm.group(2) else s_v
                        slices.append((s_v, e_v))

    if is_multi_slice and slices:
        slice_blocks: List[str] = []
        total_lines_rendered = 0
        pattern = _compile_grep_pattern(grep) if grep else None
        truncated_multi = False

        for idx, (s_val, e_val) in enumerate(slices, 1):
            if total_lines_rendered >= MAX_MULTI_PEEK_LINES:
                truncated_multi = True
                break

            start_idx = max(0, s_val - 1)
            end_idx = min(len(raw_lines), e_val)
            slice_lines = raw_lines[start_idx:end_idx]

            rendered_lines = []
            for i, line in enumerate(slice_lines):
                if total_lines_rendered >= MAX_MULTI_PEEK_LINES:
                    truncated_multi = True
                    break
                real_line_num = start_idx + i + 1
                if pattern:
                    if pattern.search(line):
                        rendered_lines.append(f"{real_line_num}: {_truncate_peek_line(line)}")
                        total_lines_rendered += 1
                else:
                    rendered_lines.append(f"{real_line_num}: {_truncate_peek_line(line)}")
                    total_lines_rendered += 1

            if rendered_lines:
                block_content = "".join(rendered_lines).rstrip()
                slice_blocks.append(f"--- [Slice {idx}: lines {s_val}-{e_val}] ---\n{block_content}")

        output_text = "\n\n".join(slice_blocks)
        if truncated_multi:
            output_text += f"\n\n... [Showing {total_lines_rendered} lines — capped at {MAX_MULTI_PEEK_LINES} lines across all slices]"

        result = (
            f"🔍 [TokenBouncer Peek: {source_label} | {total_lines_rendered} lines across {len(slice_blocks)} slices]\n"
            f"---------------------------------------------------\n"
            f"{output_text.rstrip()}\n"
            f"---------------------------------------------------"
        )
        return _finalize_peek_output(result)

    # Grep-only mode: when grep is provided and lines is None (or blank string), return ±2 context hunks
    lines_omitted = lines is None or (isinstance(lines, str) and not lines.strip())
    if grep and lines_omitted:
        pattern = _compile_grep_pattern(grep)
        match_indices = [i for i, line in enumerate(raw_lines) if pattern.search(line)]

        if not match_indices:
            result = (
                f"🔍 [TokenBouncer Peek: {source_label} | 0 matches for {grep!r}]\n"
                f"---------------------------------------------------\n"
                f"(No matching lines found)\n"
                f"---------------------------------------------------"
            )
            return _finalize_peek_output(result)

        merged_hunks: List[Tuple[int, int]] = []
        for m_idx in match_indices:
            win_start = max(0, m_idx - 2)
            win_end = min(len(raw_lines) - 1, m_idx + 2)
            if merged_hunks and win_start <= merged_hunks[-1][1] + 1:
                merged_hunks[-1] = (merged_hunks[-1][0], max(merged_hunks[-1][1], win_end))
            else:
                merged_hunks.append((win_start, win_end))

        total_context_lines = sum((h_end - h_start + 1) for h_start, h_end in merged_hunks)
        rendered_parts: List[str] = []
        rendered_count = 0
        capped = False

        for h_idx, (h_start, h_end) in enumerate(merged_hunks):
            if rendered_count >= MAX_PEEK_LINES:
                capped = True
                break
            if h_idx > 0:
                rendered_parts.append("--\n")
            for idx in range(h_start, h_end + 1):
                if rendered_count >= MAX_PEEK_LINES:
                    capped = True
                    break
                line_num = idx + 1
                rendered_parts.append(f"{line_num}: {_truncate_peek_line(raw_lines[idx])}")
                rendered_count += 1

        output_text = "".join(rendered_parts)
        if capped:
            output_text += (
                f"\n... [Showing {MAX_PEEK_LINES} of {total_context_lines} context lines "
                f"across {len(match_indices)} matches — narrow your grep or pass lines]"
            )

        result = (
            f"🔍 [TokenBouncer Peek: {source_label} | {len(match_indices)} matches (±2 context, {rendered_count} lines)]\n"
            f"---------------------------------------------------\n"
            f"{output_text.rstrip()}\n"
            f"---------------------------------------------------"
        )
        return _finalize_peek_output(result)

    # Single-slice range if requested
    start_idx = 0
    end_idx = len(raw_lines)

    if lines is not None:
        if isinstance(lines, (list, tuple)) and len(lines) >= 1:
            s_val = int(lines[0])
            e_val = int(lines[1]) if len(lines) > 1 else s_val
            start_idx = max(0, s_val - 1)
            end_idx = min(len(raw_lines), e_val)
        elif isinstance(lines, int) and not isinstance(lines, bool):
            s_val = lines
            e_val = lines
            start_idx = max(0, s_val - 1)
            end_idx = min(len(raw_lines), e_val)
        elif isinstance(lines, str) and lines.strip():
            line_clean = lines.strip()
            range_match = re.match(r"^(\d+)(?:-(\d+))?$", line_clean)
            if range_match:
                s_val = int(range_match.group(1))
                e_val = int(range_match.group(2)) if range_match.group(2) else s_val
                start_idx = max(0, s_val - 1)
                end_idx = min(len(raw_lines), e_val)

    selected_lines = raw_lines[start_idx:end_idx]

    # Apply grep filter if requested
    if grep:
        pattern = _compile_grep_pattern(grep)
        filtered = []
        for i, line in enumerate(selected_lines):
            real_line_num = start_idx + i + 1
            if pattern.search(line):
                filtered.append(f"{real_line_num}: {_truncate_peek_line(line)}")
        selected_lines = filtered
    else:
        selected_lines = [f"{start_idx + i + 1}: {_truncate_peek_line(line)}" for i, line in enumerate(selected_lines)]

    total_count = len(selected_lines)
    truncated = False
    if total_count > MAX_PEEK_LINES:
        selected_lines = selected_lines[:MAX_PEEK_LINES]
        truncated = True

    output_text = "".join(selected_lines)
    if truncated:
        output_text += f"\n... [Showing {MAX_PEEK_LINES} of {total_count} lines — narrow your line range or grep]"

    result = (
        f"🔍 [TokenBouncer Peek: {source_label} | {len(selected_lines)} lines]\n"
        f"---------------------------------------------------\n"
        f"{output_text.rstrip()}\n"
        f"---------------------------------------------------"
    )
    return _finalize_peek_output(result)
