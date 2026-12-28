"""
TokenBouncer — Centralized Configuration & Path Resolution (config.py)
======================================================================
Provides lazy, side-effect-free resolution for TokenBouncer state directories,
project roots, JSON configuration, and opt-in feature flags.
"""

import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SENSITIVE_DIR_PARTS = {
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
}
_SENSITIVE_FILENAMES = {
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".env",
    ".envrc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".htpasswd",
    ".pgpass",
    ".my.cnf",
    ".s3cfg",
    ".secrets",
    "credentials.json",
    "credentials.yaml",
    "credentials.yml",
    "client_secret.json",
    "client_secrets.json",
    "service-account.json",
    "service_account.json",
    "secrets.yaml",
    "secrets.yml",
    "secrets.json",
    "secrets.toml",
    "secret.yaml",
    "secret.yml",
    "secret.json",
    "vault.yaml",
    "vault.yml",
    "kubeconfig",
    "terraform.tfstate",
    "terraform.tfstate.backup",
}
_SENSITIVE_EXTENSIONS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".ppk",
    ".keystore",
    ".jks",
    ".kdbx",
    ".ovpn",
)
_SENSITIVE_TWO_SEGMENT_PATHS = {
    (".config", "gh"),
    (".config", "gcloud"),
    (".git", "config"),
}
_SYSTEM_TOP_DIRS_ALL = {
    "etc",
    "proc",
    "sys",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system volume information",
    "$recycle.bin",
    "recovery",
}
_SYSTEM_TWO_LEVEL_ALL = {("private", "etc")}
_SYSTEM_TOP_DIRS_POSIX = {
    "dev",
    "boot",
    "sbin",
    "bin",
    "lib",
    "lib64",
    "root",
    "system",
    "applications",
}
_SYSTEM_TWO_LEVEL_POSIX = {("usr", "sbin"), ("usr", "bin"), ("var", "run")}

_ERROR_HANDLER_LOCK = threading.Lock()
_SHARED_ERROR_HANDLER: Optional[logging.Handler] = None


class _LazyErrorFileHandler(RotatingFileHandler):
    """RotatingFileHandler writing WARNING+ logs to ~/.tokenbouncer/errors.log lazily."""

    def __init__(self, max_bytes: int = 1_000_000, backup_count: int = 3) -> None:
        initial_path = str(Path.home() / ".tokenbouncer" / "errors.log")
        super().__init__(
            initial_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=True,
        )
        self.setLevel(logging.WARNING)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        self._tokenbouncer_error_handler = True

    def _sync_target_path(self) -> None:
        desired = os.path.abspath(str(Path.home() / ".tokenbouncer" / "errors.log"))
        if self.baseFilename != desired:
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            self.baseFilename = desired

    def _open(self):  # type: ignore[override]
        self._sync_target_path()
        Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
        return super()._open()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._sync_target_path()
            super().emit(record)
        except OSError:
            self.handleError(record)


def _get_shared_error_handler() -> Optional[logging.Handler]:
    """Create or return the process-wide lazy RotatingFileHandler (fail-open)."""
    global _SHARED_ERROR_HANDLER
    with _ERROR_HANDLER_LOCK:
        if _SHARED_ERROR_HANDLER is not None:
            return _SHARED_ERROR_HANDLER
        try:
            _SHARED_ERROR_HANDLER = _LazyErrorFileHandler()
        except (OSError, RuntimeError) as exc:
            logging.getLogger(__name__).debug("Rotating error handler initialization skipped: %s", exc)
            return None
        return _SHARED_ERROR_HANDLER


def _ensure_error_handler(target_logger: logging.Logger) -> None:
    """Attach the shared rotating error handler once without duplicating handlers."""
    handler = _get_shared_error_handler()
    if handler is None:
        return
    with _ERROR_HANDLER_LOCK:
        if not any(getattr(h, "_tokenbouncer_error_handler", False) for h in target_logger.handlers):
            target_logger.addHandler(handler)


def get_error_logger() -> logging.Logger:
    """Return the root TokenBouncer error logger backed by ~/.tokenbouncer/errors.log."""
    pkg_logger = logging.getLogger("tokenbouncer")
    _ensure_error_handler(pkg_logger)
    return pkg_logger


def get_logger(name: str) -> logging.Logger:
    """Return a module-scoped logger wired to the shared rotating error log."""
    pkg_logger = logging.getLogger("tokenbouncer")
    _ensure_error_handler(pkg_logger)
    mod_logger = logging.getLogger(name)
    if name != "tokenbouncer" and not name.startswith("tokenbouncer."):
        _ensure_error_handler(mod_logger)
    return mod_logger


logger = get_logger(__name__)


def get_default_timeout() -> int:
    """Return default command timeout in seconds (TOKENBOUNCER_TIMEOUT or 600)."""
    raw = os.environ.get("TOKENBOUNCER_TIMEOUT")
    if raw is None or not raw.strip():
        return 600
    try:
        val = int(raw.strip())
        if val > 0:
            return val
        logger.warning("Invalid TOKENBOUNCER_TIMEOUT (must be positive): %r; using 600", raw)
    except ValueError as exc:
        logger.warning("Invalid TOKENBOUNCER_TIMEOUT %r (%s); using 600", raw, exc)
    return 600


def _has_parent_traversal(raw_path: str) -> bool:
    """Return True if raw_path contains any explicit '..' parent-directory segment."""
    return ".." in raw_path.replace("\\", "/").split("/")


def _path_segments_lower(path: Path) -> List[str]:
    """Return lowercase path segments normalized across POSIX and Windows separators."""
    return [seg.lower() for seg in str(path).replace("\\", "/").split("/") if seg and seg != "."]


def _is_sensitive_path(path: Path) -> bool:
    """Return True if path references blocked secrets or credential files."""
    segments = _path_segments_lower(path)
    if not segments:
        return False
    for seg in segments:
        if seg == ".env.example":
            continue
        if seg == ".env" or seg.startswith(".env.") or seg.endswith(".env") or ".env." in seg:
            return True
        if seg in _SENSITIVE_DIR_PARTS or seg in _SENSITIVE_FILENAMES:
            return True
        if seg.endswith(_SENSITIVE_EXTENSIONS):
            return True
        if seg.startswith("client_secret") and seg.endswith(".json"):
            return True
    for i in range(len(segments) - 1):
        if (segments[i], segments[i + 1]) in _SENSITIVE_TWO_SEGMENT_PATHS:
            return True
    return False


def _is_system_path(path: Path) -> bool:
    """Return True if path points to a filesystem root or OS system directory."""
    if path.anchor:
        rel_parts = [p.lower() for p in path.parts[1:]]
        if not rel_parts:
            return True
        top = rel_parts[0]
        if top in _SYSTEM_TOP_DIRS_ALL:
            return True
        if len(rel_parts) >= 2 and (rel_parts[0], rel_parts[1]) in _SYSTEM_TWO_LEVEL_ALL:
            return True
        if os.name != "nt":
            if top in _SYSTEM_TOP_DIRS_POSIX:
                return True
            if len(rel_parts) >= 2 and (rel_parts[0], rel_parts[1]) in _SYSTEM_TWO_LEVEL_POSIX:
                return True
        else:
            try:
                resolved = path.resolve(strict=False)
            except OSError as exc:
                logger.warning("Failed to resolve Windows path %s for system check: %s", path, exc)
                resolved = path
            for env_var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
                val = os.environ.get(env_var, "").strip()
                if not val:
                    continue
                try:
                    env_dir = Path(val).resolve(strict=False)
                    if resolved.is_relative_to(env_dir):
                        return True
                except OSError as exc:
                    logger.warning("Skipping unresolvable system env dir %s=%r: %s", env_var, val, exc)
    return False


def _get_home_dir() -> Optional[Path]:
    """Return resolved user home directory, or None if unavailable."""
    try:
        return Path.home().resolve()
    except (RuntimeError, OSError) as exc:
        logger.warning("Unable to resolve user home directory: %s", exc)
        return None


def _get_home_dirs() -> List[Path]:
    """Return all resolved home/user-profile roots (Path.home(), HOME, USERPROFILE)."""
    homes: List[Path] = []
    primary = _get_home_dir()
    if primary is not None:
        homes.append(primary)
    for env_var in ("HOME", "USERPROFILE"):
        val = os.environ.get(env_var, "").strip()
        if not val:
            continue
        try:
            resolved = Path(val).resolve(strict=False)
            if resolved not in homes:
                homes.append(resolved)
        except OSError as exc:
            logger.warning("Unable to resolve %s=%r: %s", env_var, val, exc)
    return homes


def _is_disallowed_root(directory: Path) -> bool:
    """Return True if directory must never be used or auto-discovered as a project root."""
    if _is_sensitive_path(directory) or _is_system_path(directory):
        return True
    if directory == directory.parent:
        return True
    parts_lower = [p.lower() for p in directory.parts]
    for i in range(len(parts_lower) - 2):
        if parts_lower[i] == "appdata" and parts_lower[i + 1] == "local" and parts_lower[i + 2] == "programs":
            return True
    if directory.name.lower() == "appdata":
        return True
    if len(parts_lower) >= 2 and parts_lower[-2] == "appdata" and parts_lower[-1] in ("local", "roaming", "locallow"):
        return True
    if len(parts_lower) in (2, 3) and parts_lower[1] in ("users", "home"):
        return True
    try:
        resolved_dir = directory.resolve(strict=False)
    except OSError as exc:
        logger.warning("Failed to resolve directory %s for root validation: %s", directory, exc)
        resolved_dir = directory
    try:
        temp_root = Path(tempfile.gettempdir()).resolve(strict=False)
        if directory == temp_root or resolved_dir == temp_root:
            return True
    except OSError as exc:
        logger.warning("Failed to compare directory %s with temp root: %s", directory, exc)
    for env_var in ("APPDATA", "LOCALAPPDATA"):
        val = os.environ.get(env_var, "").strip()
        if not val:
            continue
        try:
            env_dir = Path(val).resolve(strict=False)
            if directory == env_dir or resolved_dir == env_dir:
                return True
        except OSError as exc:
            logger.warning("Failed to compare directory %s with %s=%r: %s", directory, env_var, val, exc)
    for home in _get_home_dirs():
        if directory == home or resolved_dir == home:
            return True
    return False


_SESSION_ROOT_LOCK = threading.Lock()
_SESSION_PROJECT_ROOT: Optional[Path] = None
_GIT_EXCLUDE_CHECKED_ROOTS: set[Path] = set()


def _is_valid_session_project_root(root: Path) -> bool:
    """Return True if root is an existing, allowed project directory with .git or .tokenbouncer."""
    try:
        if not root.exists() or not root.is_dir():
            return False
        resolved = root.resolve(strict=False)
        if _is_disallowed_root(root) or _is_disallowed_root(resolved):
            return False
        if _is_sensitive_path(root) or _is_sensitive_path(resolved):
            return False
        if _is_system_path(root) or _is_system_path(resolved):
            return False
        return (resolved / ".git").exists() or (resolved / ".tokenbouncer").exists()
    except OSError as exc:
        logger.warning("Failed validating session project root %s: %s", root, exc)
        return False


def get_session_project_root() -> Optional[Path]:
    """Return the cached session project root if still valid, otherwise clear and return None."""
    global _SESSION_PROJECT_ROOT
    with _SESSION_ROOT_LOCK:
        root = _SESSION_PROJECT_ROOT
        if root is None:
            return None
        if not _is_valid_session_project_root(root):
            _SESSION_PROJECT_ROOT = None
            return None
        return root


def set_session_project_root(root: Optional[Path]) -> None:
    """Remember a validated session project root, or clear it when root is None."""
    global _SESSION_PROJECT_ROOT
    with _SESSION_ROOT_LOCK:
        if root is None:
            _SESSION_PROJECT_ROOT = None
            return
        try:
            resolved = Path(root).resolve(strict=False)
        except OSError as exc:
            logger.warning("Failed resolving session project root %s: %s", root, exc)
            return
        if _is_valid_session_project_root(resolved):
            _SESSION_PROJECT_ROOT = resolved


def reset_session_project_root() -> None:
    """Clear the cached session project root."""
    global _SESSION_PROJECT_ROOT
    with _SESSION_ROOT_LOCK:
        _SESSION_PROJECT_ROOT = None


def ensure_git_info_exclude(bouncer_dir: Path) -> bool:
    """Ensure .tokenbouncer/ is listed in the repo's local .git/info/exclude (never .gitignore)."""
    try:
        target_dir = Path(bouncer_dir)
        repo_dir = target_dir.parent if target_dir.name == ".tokenbouncer" else target_dir
        git_entry = repo_dir / ".git"

        if git_entry.is_dir():
            git_dir = git_entry
        elif git_entry.is_file():
            raw_gitfile = git_entry.read_text(encoding="utf-8", errors="replace")
            gitdir_val: Optional[str] = None
            for line in raw_gitfile.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_val = stripped.split(":", 1)[1].strip()
                    break
            if not gitdir_val:
                return False
            git_dir = Path(gitdir_val)
            if not git_dir.is_absolute():
                git_dir = (repo_dir / git_dir).resolve(strict=False)
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                common_val = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                if common_val:
                    common_path = Path(common_val)
                    if not common_path.is_absolute():
                        common_path = (git_dir / common_path).resolve(strict=False)
                    git_dir = common_path
        else:
            return False

        info_dir = git_dir / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude_file = info_dir / "exclude"

        existing = ""
        if exclude_file.is_file():
            existing = exclude_file.read_text(encoding="utf-8", errors="replace")
            for line in existing.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped in (".tokenbouncer/", ".tokenbouncer"):
                    return False

        prefix = "\n" if existing and not existing.endswith("\n") else ""
        entry = f"{prefix}# TokenBouncer local workspace cache\n.tokenbouncer/\n"
        with open(exclude_file, "a", encoding="utf-8") as f:
            f.write(entry)
        return True
    except OSError as exc:
        logger.warning("Failed updating .git/info/exclude for %s: %s", bouncer_dir, exc)
        return False


def _find_enclosing_project_root(start_path: Path) -> Optional[Path]:
    """Walk upward from start_path to locate the nearest enclosing .git or .tokenbouncer root."""
    try:
        is_non_symlink_dir = (not start_path.is_symlink()) and start_path.is_dir()
    except OSError as exc:
        logger.warning("Failed to stat start_path %s: %s", start_path, exc)
        is_non_symlink_dir = False
    curr = start_path if is_non_symlink_dir else start_path.parent

    for candidate in (curr, *curr.parents):
        try:
            if candidate.is_symlink():
                continue
        except OSError as exc:
            logger.warning("Failed symlink check on %s: %s", candidate, exc)
            continue
        cand_resolved = candidate.resolve(strict=False)
        if _is_disallowed_root(candidate) or _is_disallowed_root(cand_resolved):
            break
        try:
            if (candidate / ".git").exists() or (candidate / ".tokenbouncer").exists():
                return cand_resolved
        except OSError as exc:
            logger.warning("Failed marker check on %s: %s", candidate, exc)
            continue
    return None


def _is_literal_home_reference(raw_path: str) -> bool:
    """Return True if raw_path is an explicit home token like '~', '$HOME', or '%USERPROFILE%'."""
    stripped = raw_path.strip().rstrip("/\\")
    return stripped in ("~", "$HOME", "${HOME}", "%USERPROFILE%", "%HOME%")


def _validate_explicit_root(raw_root: str, label: str) -> Path:
    """Validate an explicit cwd or TOKENBOUNCER_ROOT directory and return its resolved path."""
    stripped = raw_root.strip()
    if _has_parent_traversal(stripped):
        raise PermissionError(f"Access denied: parent traversal in {label} '{raw_root}' is blocked")
    if _is_literal_home_reference(stripped):
        raise PermissionError(f"Access denied: home directory {label} '{raw_root}' is blocked")
    expanded = os.path.expandvars(os.path.expanduser(stripped))
    root_raw = Path(expanded)
    root_resolved = root_raw.resolve(strict=False)
    if _is_sensitive_path(root_raw) or _is_sensitive_path(root_resolved):
        raise PermissionError(f"Access denied: sensitive {label} '{raw_root}' is blocked")
    if _is_system_path(root_raw) or _is_system_path(root_resolved):
        raise PermissionError(f"Access denied: system {label} '{raw_root}' is blocked")
    if ((root_raw.is_absolute() or bool(root_raw.anchor)) and root_raw == root_raw.parent) or (
        root_resolved == root_resolved.parent
    ):
        raise PermissionError(f"Access denied: filesystem root {label} '{raw_root}' is blocked")
    if _is_disallowed_root(root_raw) or _is_disallowed_root(root_resolved):
        raise PermissionError(f"Access denied: disallowed root {label} '{raw_root}' is blocked")
    enclosing = _find_enclosing_project_root(root_resolved)
    if enclosing is None:
        raise PermissionError(
            f"Access denied: {label} '{raw_root}' is outside any recognized project root (.git or .tokenbouncer)"
        )
    return root_resolved


def resolve_workspace_root(
    target_path: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Path:
    """Resolve the active workspace root with strict precedence and global-launcher fallback."""
    if cwd and cwd.strip():
        validated_cwd = _validate_explicit_root(cwd.strip(), "cwd")
        enclosing = _find_enclosing_project_root(validated_cwd)
        if enclosing is not None:
            set_session_project_root(enclosing)
        return validated_cwd

    env_root = os.environ.get("TOKENBOUNCER_ROOT", "").strip()
    if env_root:
        validated_env = _validate_explicit_root(env_root, "TOKENBOUNCER_ROOT")
        enclosing = _find_enclosing_project_root(validated_env)
        if enclosing is not None:
            set_session_project_root(enclosing)
        return validated_env

    curr_cwd = Path.cwd().resolve()
    cwd_project = _find_enclosing_project_root(curr_cwd)
    if cwd_project is not None:
        set_session_project_root(cwd_project)
        return cwd_project

    is_abs_target = False
    if target_path and target_path.strip():
        expanded = os.path.expandvars(os.path.expanduser(target_path))
        raw = Path(expanded)
        is_abs_target = raw.is_absolute() or bool(raw.anchor)
        if raw.is_absolute():
            discovered = _find_enclosing_project_root(raw)
            if discovered is not None:
                set_session_project_root(discovered)
                return discovered

    if not is_abs_target:
        session_root = get_session_project_root()
        if session_root is not None:
            return session_root
        raise PermissionError(
            f"Access denied: '{target_path or '.'}' is outside any recognized project root (.git or .tokenbouncer). "
            f"Hint: current working directory '{curr_cwd}' is not a project root; "
            f"pass an explicit cwd='<project_root>' or an absolute path."
        )

    raise PermissionError(
        f"Access denied: '{target_path or '.'}' is outside any recognized project root (.git or .tokenbouncer)"
    )


def _is_allowed_external_cache_path(resolved: Path) -> bool:
    """Return True iff resolved sits inside ~/.tokenbouncer/workspaces/<hash>/cache/ or ~/.tokenbouncer/cache/."""
    home = _get_home_dir()
    if home is None:
        return False
    tb_home = (home / ".tokenbouncer").resolve(strict=False)
    global_cache = (tb_home / "cache").resolve(strict=False)
    if resolved.is_relative_to(global_cache):
        return True
    workspaces_root = (tb_home / "workspaces").resolve(strict=False)
    if resolved.is_relative_to(workspaces_root):
        rel = resolved.relative_to(workspaces_root)
        if len(rel.parts) >= 3 and rel.parts[1].lower() == "cache":
            return True
    return False


def validate_workspace_path(
    target_path: str,
    cwd: Optional[str] = None,
    allow_cache: bool = True,
) -> Path:
    """Validate that target_path stays within workspace (or cache) and is not sensitive or system."""
    if _has_parent_traversal(target_path):
        raise PermissionError(f"Access denied: parent traversal in '{target_path}' is blocked")
    if _is_literal_home_reference(target_path):
        raise PermissionError(f"Access denied: home directory '{target_path}' is blocked")

    expanded = os.path.expandvars(os.path.expanduser(target_path))
    raw = Path(expanded)
    is_abs = raw.is_absolute() or bool(raw.anchor)

    if _is_sensitive_path(raw):
        raise PermissionError(f"Access denied: sensitive path '{target_path}' is blocked")
    if is_abs and _is_system_path(raw):
        raise PermissionError(f"Access denied: system path '{target_path}' is blocked")
    if is_abs:
        raw_resolved_pre = raw.resolve(strict=False)
        if _is_sensitive_path(raw_resolved_pre):
            raise PermissionError(f"Access denied: sensitive path '{target_path}' is blocked")
        if _is_system_path(raw_resolved_pre):
            raise PermissionError(f"Access denied: system path '{target_path}' is blocked")
        if allow_cache and _is_allowed_external_cache_path(raw_resolved_pre):
            return raw_resolved_pre

    if cwd and cwd.strip() and not is_abs:
        workspace_root = _validate_explicit_root(cwd.strip(), "cwd")
        enclosing = _find_enclosing_project_root(workspace_root)
        if enclosing is not None:
            set_session_project_root(enclosing)
        candidate = workspace_root / raw
    else:
        workspace_root = resolve_workspace_root(target_path=target_path, cwd=cwd)
        if is_abs:
            candidate = raw
        elif not (cwd and cwd.strip()):
            curr_cwd = Path.cwd().resolve()
            if curr_cwd.is_relative_to(workspace_root) and (curr_cwd / raw).exists():
                candidate = curr_cwd / raw
            else:
                candidate = workspace_root / raw
        else:
            candidate = workspace_root / raw

    if _is_sensitive_path(candidate):
        raise PermissionError(f"Access denied: sensitive path '{target_path}' is blocked")
    if _is_system_path(candidate):
        raise PermissionError(f"Access denied: system path '{target_path}' is blocked")

    resolved = candidate.resolve(strict=False)

    if _is_sensitive_path(resolved):
        raise PermissionError(f"Access denied: sensitive path '{target_path}' is blocked")
    if _is_system_path(resolved):
        raise PermissionError(f"Access denied: system path '{target_path}' is blocked")

    in_workspace = resolved.is_relative_to(workspace_root)
    in_cache = False
    if allow_cache:
        cache_roots = [
            (workspace_root / ".tokenbouncer" / "cache").resolve(strict=False),
            (get_tokenbouncer_dir(str(workspace_root)) / "cache").resolve(strict=False),
        ]
        if (
            cwd
            or os.environ.get("TOKENBOUNCER_DIR", "").strip()
            or os.environ.get("TOKENBOUNCER_STATE_DIR", "").strip()
        ):
            cache_roots.append((get_tokenbouncer_dir(cwd) / "cache").resolve(strict=False))
        in_cache = any(resolved.is_relative_to(cr) for cr in cache_roots) or _is_allowed_external_cache_path(
            resolved
        )

    if not (in_workspace or in_cache):
        raise PermissionError(
            f"Access denied: '{target_path}' escapes workspace root '{workspace_root}'"
        )

    return resolved


def _ensure_git_exclude_once(repo_root: Path) -> None:
    """Run ensure_git_info_exclude(repo_root) at most once per repo root per process."""
    resolved = repo_root.resolve(strict=False)
    if resolved in _GIT_EXCLUDE_CHECKED_ROOTS:
        return
    _GIT_EXCLUDE_CHECKED_ROOTS.add(resolved)
    if (resolved / ".git").exists():
        ensure_git_info_exclude(resolved)


def is_repo_opted_in(repo_root: Path) -> bool:
    """Return True iff repo_root has explicitly opted in via a local .tokenbouncer/ directory."""
    try:
        return (Path(repo_root) / ".tokenbouncer").is_dir()
    except OSError as exc:
        logger.warning("Failed to check opt-in state for %s: %s", repo_root, exc)
        return False


def get_external_workspace_dir(repo_root: Path) -> Path:
    """Return the external per-workspace state dir ~/.tokenbouncer/workspaces/<sha256[:12]>."""
    resolved_str = str(Path(repo_root).resolve())
    digest = hashlib.sha256(resolved_str.encode("utf-8")).hexdigest()[:12]
    return Path.home() / ".tokenbouncer" / "workspaces" / digest


def get_tokenbouncer_dir(cwd: Optional[str] = None) -> Path:
    """Resolve the active TokenBouncer state directory without creating it or touching non-opted-in repos."""
    for env_name in ("TOKENBOUNCER_DIR", "TOKENBOUNCER_STATE_DIR"):
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return Path(env_val).expanduser().resolve()

    curr = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    project_root = _find_enclosing_project_root(curr)
    if project_root is not None:
        if is_repo_opted_in(project_root):
            _ensure_git_exclude_once(project_root)
            return project_root / ".tokenbouncer"
        return get_external_workspace_dir(project_root)

    if not cwd:
        home = _get_home_dir()
        if home is not None:
            return home / ".tokenbouncer"
        return Path.home() / ".tokenbouncer"

    return get_external_workspace_dir(curr)


def get_project_session_state_path(cwd: Optional[str] = None) -> Optional[Path]:
    """Return <project_root>/.tokenbouncer/session_state.md ONLY for opted-in repos; else None."""
    try:
        curr = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    except OSError as exc:
        logger.warning("Failed to resolve cwd %r for session_state path: %s", cwd, exc)
        return None
    project_root = _find_enclosing_project_root(curr)
    if project_root is None:
        return None
    if not is_repo_opted_in(project_root):
        return None
    return project_root / ".tokenbouncer" / "session_state.md"


def get_project_root(cwd: Optional[str] = None) -> Path:
    """Resolve the nearest project root containing .git or pyproject.toml."""
    env_val = os.environ.get("TOKENBOUNCER_ROOT", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()

    curr = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    for candidate in (curr, *curr.parents):
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").exists():
            return candidate

    return curr


def _read_json_dict(path: Path) -> Dict[str, Any]:
    """Read a JSON object from disk, returning {} if missing, unreadable, or invalid."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Failed to read JSON config %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def load_config(cwd: Optional[str] = None) -> Dict[str, Any]:
    """Load global ~/.tokenbouncer/config.json overlaid with workspace config.json."""
    merged = _read_json_dict(Path.home() / ".tokenbouncer" / "config.json")
    local_cfg = _read_json_dict(get_tokenbouncer_dir(cwd) / "config.json")
    merged.update(local_cfg)
    return merged


DEFAULT_CACHE_GUARD_ENABLED = True
DEFAULT_CACHE_TTL_SECONDS = 300
DEFAULT_CACHE_COLD_MIN_TURNS = 15
DEFAULT_CACHE_COLD_MIN_TOKENS = 35000
DEFAULT_MARATHON_TURN_LIMIT = 40


def _parse_bool(value: Any, default: bool = False) -> bool:
    """Safely parse boolean config values (avoiding bool('false') == True)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off", ""):
            return False
        return default
    return default


def _parse_int(value: Any, default: int, min_value: int = 1) -> int:
    """Strictly parse bounded integer config values, rejecting bools and floats."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            parsed = int(stripped)
        except ValueError:
            return default
    else:
        return default
    return parsed if parsed >= min_value else default


def _is_truthy_env(names: Tuple[str, ...]) -> Optional[bool]:
    """Parse boolean env vars from a prioritized tuple of names."""
    for name in names:
        raw = os.environ.get(name)
        if raw is None:
            continue
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    return None


def is_obsidian_enabled(cwd: Optional[str] = None) -> bool:
    """Return whether Obsidian vault integration is enabled (opt-in)."""
    env_flag = _is_truthy_env(("TOKENBOUNCER_OBSIDIAN_ENABLED", "TOKENBOUNCER_ENABLE_VAULT"))
    if env_flag is not None:
        return env_flag
    return _parse_bool(load_config(cwd).get("obsidian_enabled", False), default=False)


def is_ollama_enabled(cwd: Optional[str] = None) -> bool:
    """Return whether local Ollama integration is enabled (opt-in)."""
    env_flag = _is_truthy_env(("TOKENBOUNCER_OLLAMA_ENABLED",))
    if env_flag is not None:
        return env_flag
    return _parse_bool(load_config(cwd).get("ollama_enabled", False), default=False)


def is_band_enabled(cwd: Optional[str] = None) -> bool:
    """Return whether TokenBouncer Band integration is enabled (opt-in)."""
    env_flag = _is_truthy_env(("TOKENBOUNCER_BAND_ENABLED",))
    if env_flag is not None:
        return env_flag
    return _parse_bool(load_config(cwd).get("band_enabled", False), default=False)


def is_auto_update_enabled(cwd: Optional[str] = None) -> bool:
    """Return whether background auto-update checks are enabled (opt-in)."""
    env_flag = _is_truthy_env(("TOKENBOUNCER_AUTO_UPDATE",))
    if env_flag is not None:
        return env_flag
    return _parse_bool(load_config(cwd).get("auto_update", False), default=False)


def is_cache_guard_enabled(cwd: Optional[str] = None) -> bool:
    """Return whether the pre-flight cache & thread guard is enabled."""
    env_flag = _is_truthy_env(("TOKENBOUNCER_CACHE_GUARD_ENABLED",))
    if env_flag is not None:
        return env_flag
    return _parse_bool(
        load_config(cwd).get("cache_guard_enabled", DEFAULT_CACHE_GUARD_ENABLED),
        default=DEFAULT_CACHE_GUARD_ENABLED,
    )


def get_cache_guard_config(cwd: Optional[str] = None) -> Dict[str, Any]:
    """Return validated cache & thread guard settings from global + workspace config."""
    cfg = load_config(cwd)
    return {
        "cache_guard_enabled": is_cache_guard_enabled(cwd),
        "cache_ttl_seconds": _parse_int(
            cfg.get("cache_ttl_seconds"),
            DEFAULT_CACHE_TTL_SECONDS,
            min_value=1,
        ),
        "cache_cold_min_turns": _parse_int(
            cfg.get("cache_cold_min_turns"),
            DEFAULT_CACHE_COLD_MIN_TURNS,
            min_value=1,
        ),
        "cache_cold_min_tokens": _parse_int(
            cfg.get("cache_cold_min_tokens"),
            DEFAULT_CACHE_COLD_MIN_TOKENS,
            min_value=1,
        ),
        "marathon_turn_limit": _parse_int(
            cfg.get("marathon_turn_limit"),
            DEFAULT_MARATHON_TURN_LIMIT,
            min_value=1,
        ),
    }


def get_vault_path(cwd: Optional[str] = None) -> Optional[Path]:
    """Return the configured Obsidian vault path without creating directories."""
    env_val = os.environ.get("TOKENBOUNCER_VAULT_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()

    cfg_val = load_config(cwd).get("vault_path")
    if isinstance(cfg_val, str) and cfg_val.strip():
        return Path(cfg_val.strip()).expanduser()

    return None
