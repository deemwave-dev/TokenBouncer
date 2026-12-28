#!/usr/bin/env python3
"""
TokenBouncer — 1-Click Cross-Platform Installer (install.py)
============================================================
Automates configuration of TokenBouncer across Windows, macOS, and Linux:
1. Detects base Python interpreter (bypassing temporary venvs) and relocates
   runtime to permanent ~/.tokenbouncer/bin (immune to Downloads folder deletion).
2. Discovers or configures local architecture notes directory (e.g. Obsidian).
3. Safely backs up (*.bak) and injects TokenBouncer FastMCP server into IDEs.
4. Installs native Claude Code PreToolUse & PreCompact hooks with compliant schema.
5. Injects global rules into Antigravity/Gemini and Cline / Roo Code directories.
6. Installs TokenBouncer CLI into active Python environment via `pip install -e .`.
7. Displays high-visibility IDE restart banner.
"""

import sys
import os
import json
import shutil
import subprocess
import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from tokenbouncer.config import get_logger

try:
    from tokenbouncer import __version__
except ImportError:
    __version__ = "3.2.4"

logger = get_logger(__name__)

# Enforce UTF-8 on Windows terminal
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent if (PACKAGE_ROOT.parent / "pyproject.toml").exists() else PACKAGE_ROOT
RULES_TEMPLATE_PATH = PACKAGE_ROOT / "RULES_TEMPLATE.md"
CONFIG_FILE_PATH = Path.home() / ".tokenbouncer" / "config.json"

PERMANENT_BIN_DIR = Path.home() / ".tokenbouncer" / "bin"
PERMANENT_SERVER_PATH = PERMANENT_BIN_DIR / "tokenbouncer" / "server.py"

RULES_START_MARKER = "<!-- TOKENBOUNCER:START -->"
RULES_END_MARKER = "<!-- TOKENBOUNCER:END -->"


def is_ephemeral_uvx_path(path_str: Optional[str]) -> bool:
    """
    Return True if path_str points inside an ephemeral uv/uvx cache environment
    (e.g. ~/.cache/uv/archive-v0/..., %LOCALAPPDATA%/uv/cache/environments-v2/...,
    ~/Library/Caches/uv/... or $UV_CACHE_DIR).
    Permanent `uv tool install` paths (e.g. .../uv/tools/...) return False.
    """
    if not path_str:
        return False

    raw = str(path_str).strip()
    if not raw:
        return False

    uv_cache_dir = os.environ.get("UV_CACHE_DIR", "").strip()
    if uv_cache_dir:
        try:
            cache_norm = os.path.normcase(os.path.abspath(os.path.expanduser(uv_cache_dir))).rstrip("/\\")
            path_norm = os.path.normcase(os.path.abspath(raw))
            if path_norm == cache_norm or path_norm.startswith(cache_norm + os.sep):
                return True
        except OSError:
            pass

    normalized = raw.replace("\\", "/").lower()
    segments = [seg for seg in normalized.split("/") if seg]

    # Permanent `uv tool install` lives under uv/tools and must NOT be treated as ephemeral
    for i in range(len(segments) - 1):
        if segments[i] == "uv" and segments[i + 1] == "tools":
            return False

    for i in range(len(segments) - 1):
        pair = (segments[i], segments[i + 1])
        if pair in (("uv", "cache"), (".cache", "uv"), ("caches", "uv")):
            return True

    has_uv_marker = any(seg in ("uv", "uvx") for seg in segments)
    if has_uv_marker:
        for seg in segments:
            if seg.startswith(("archive-v", "environments-v", "ephemeral")):
                return True
        if "uvx" in segments and any(seg in ("cache", "caches", ".cache", "tmp", "temp") for seg in segments):
            return True

    return False


def is_running_in_ephemeral_uvx(
    python_exe: Optional[str] = None,
    argv0: Optional[str] = None,
) -> bool:
    """Return True if either the active interpreter or argv[0] resides in an ephemeral uv/uvx cache."""
    exe = sys.executable if python_exe is None else python_exe
    cmd0 = (sys.argv[0] if sys.argv else "") if argv0 is None else argv0
    return is_ephemeral_uvx_path(exe) or is_ephemeral_uvx_path(cmd0)


def _resolve_permanent_tokenbouncer_cli(argv0: Optional[str] = None) -> Optional[Path]:
    """
    Return the resolved permanent `tokenbouncer` console-script path from argv[0],
    or None if argv[0] is missing, ephemeral (uv/uvx cache), or not an existing CLI executable.
    On Windows, pip's distlib launcher sets sys.argv[0] without `.exe` (e.g.
    `...\\Scripts\\tokenbouncer`), so we also probe `.exe`, `.cmd`, and `.bat`.
    """
    raw = (sys.argv[0] if sys.argv else "") if argv0 is None else argv0
    if not raw:
        return None
    raw_str = str(raw).strip()
    if not raw_str or is_ephemeral_uvx_path(raw_str):
        return None
    try:
        p = Path(raw_str)
        if p.stem.lower() != "tokenbouncer" or p.suffix.lower() not in ("", ".exe", ".cmd", ".bat"):
            return None
        candidates = [p]
        if (sys.platform == "win32" or os.name == "nt") and not p.suffix:
            candidates.extend(Path(f"{raw_str}{ext}") for ext in (".exe", ".cmd", ".bat"))
        for cand in candidates:
            if cand.is_file():
                resolved = cand.resolve()
                if not is_ephemeral_uvx_path(str(resolved)):
                    return resolved
    except OSError:
        return None
    return None


def _argv0_is_permanent_tokenbouncer_cli() -> bool:
    """Return True if invoked directly via a permanent tokenbouncer console script."""
    return _resolve_permanent_tokenbouncer_cli() is not None


def _build_mcp_server_entry(
    python_exe: str,
    vault_path: Optional[str] = None,
    argv0: Optional[str] = None,
) -> dict:
    """
    Build the MCP server manifest entry for tokenbouncer.
    When running from an ephemeral uv/uvx cache path, emits a stable
    `uvx --from tokenbouncer tokenbouncer serve` command instead of a volatile cache path.
    """
    env = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    if vault_path is not None:
        env["BOUNCER_VAULT_PATH"] = vault_path

    if is_running_in_ephemeral_uvx(python_exe, argv0=argv0):
        return {
            "command": "uvx",
            "args": ["--from", "tokenbouncer", "tokenbouncer", "serve"],
            "env": env,
        }

    return {
        "command": python_exe,
        "args": ["-X", "utf8", "-m", "tokenbouncer.server"],
        "env": env,
    }


def _safe_load_json(path: Path) -> Tuple[Optional[dict], Optional[str]]:
    """
    Safely parses a JSON object from disk.
    - Returns ({}, None) if the file does not exist or is empty.
    - Returns (None, error_msg) if malformed JSON or non-object JSON. NEVER overwrites or falls back to {}.
    """
    if not path.exists():
        return {}, None
    try:
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            return {}, None
        data = json.loads(content)
        if not isinstance(data, dict):
            return None, f"Malformed JSON in {path}: expected object, got {type(data).__name__}"
        return data, None
    except (json.JSONDecodeError, OSError) as exc:
        return None, f"Malformed JSON in {path}: {exc}"


def _write_text_with_conditional_backup(
    path: Path, new_content: str, dry_run: bool = False
) -> Tuple[bool, Optional[Path]]:
    """
    Writes `new_content` to `path` only when content actually changes.
    - If `path` already matches `new_content`, creates NO backup and performs NO write.
    - If `path` exists and differs (and not `dry_run`), creates a UTC timestamped backup
      `<filename>.bak.<YYYYMMDDTHHMMSSZ>` before writing.
    Returns `(changed, backup_path)`.
    """
    if path.exists():
        try:
            existing_content = path.read_text(encoding="utf-8")
            if existing_content == new_content:
                return False, None
        except OSError as exc:
            logger.warning("Could not read existing content of %s before write: %s", path, exc)

    if dry_run:
        return True, None

    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Optional[Path] = None
    if path.exists():
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = path.parent / f"{path.name}.bak.{ts}"
        shutil.copy2(path, backup_path)

    path.write_text(new_content, encoding="utf-8")
    return True, backup_path


def resolve_base_python() -> str:
    """
    Resolves the active Python interpreter without dereferencing venv symlinks or
    stripping back to PEP 668 externally-managed system Python.
    Preserving the active .venv interpreter path ensures IDE MCP configs and hooks
    invoke an environment where tokenbouncer and its dependencies are installed.
    """
    return os.path.abspath(sys.executable)


def verify_python_import(
    python_exe: str,
    extra_pythonpath: Optional[Path] = None,
    timeout: int = 15,
) -> Tuple[bool, str]:
    """
    Verify that `python_exe` can import `tokenbouncer` in the same environment
    that IDE MCP entries will launch.
    """
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    if extra_pythonpath is not None:
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{extra_pythonpath}{os.pathsep}{existing_pp}"
            if existing_pp
            else str(extra_pythonpath)
        )

    try:
        res = subprocess.run(
            [python_exe, "-X", "utf8", "-c", "import tokenbouncer"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
        if res.returncode == 0:
            return True, ""
        err_detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        return False, err_detail
    except Exception as exc:
        logger.warning("Failed to verify tokenbouncer import with %s: %s", python_exe, exc)
        return False, str(exc)


def relocate_to_permanent_bin(dry_run: bool = False) -> Path:
    """
    Self-relocates the tokenbouncer package to ~/.tokenbouncer/bin so that if the user
    cloned TokenBouncer into ~/Downloads or ~/Desktop and deletes it, the MCP server
    remains permanently functional.
    """
    if dry_run:
        return PERMANENT_SERVER_PATH

    PERMANENT_BIN_DIR.mkdir(parents=True, exist_ok=True)

    # Copy pyproject.toml if present in checkout
    pyproject_src = PROJECT_ROOT / "pyproject.toml"
    if pyproject_src.exists():
        shutil.copy2(pyproject_src, PERMANENT_BIN_DIR / "pyproject.toml")

    # Copy tokenbouncer package cleanly
    dst_pkg = PERMANENT_BIN_DIR / "tokenbouncer"
    if PACKAGE_ROOT.exists() and PACKAGE_ROOT.resolve() != dst_pkg.resolve():
        if dst_pkg.exists():
            shutil.rmtree(dst_pkg, ignore_errors=True)
        shutil.copytree(
            PACKAGE_ROOT,
            dst_pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".tokenbouncer"),
        )

    # Copy optional asset directories if present
    for dname in ("templates", "assets"):
        src_dir = PROJECT_ROOT / dname
        dst_dir = PERMANENT_BIN_DIR / dname
        if src_dir.exists() and src_dir.resolve() != dst_dir.resolve():
            if dst_dir.exists():
                shutil.rmtree(dst_dir, ignore_errors=True)
            shutil.copytree(src_dir, dst_dir)

    # Auto-ignore cache in permanent location as well
    tb_cache_dir = PERMANENT_BIN_DIR / ".tokenbouncer"
    tb_cache_dir.mkdir(parents=True, exist_ok=True)
    gi = tb_cache_dir / ".gitignore"
    if not gi.exists():
        gi.write_text("# TokenBouncer Cache\nlogs/\ncache/\n", encoding="utf-8")

    return PERMANENT_SERVER_PATH


def check_obsidian_vault() -> Optional[Path]:
    """
    Checks Obsidian's global system configuration (%APPDATA%/Obsidian/obsidian.json, etc.)
    to parse known vault paths. Returns the most recently used vault or one named Coding/Dev.
    """
    home = Path.home()
    candidates = []

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "Obsidian" / "obsidian.json")
    elif sys.platform == "darwin":
        candidates.append(home / "Library" / "Application Support" / "obsidian" / "obsidian.json")
    else:
        candidates.append(home / ".config" / "obsidian" / "obsidian.json")

    for c in candidates:
        if c.exists():
            try:
                data = json.loads(c.read_text(encoding="utf-8"))
                vaults = data.get("vaults", {})
                coding_vault = None
                latest_vault = None
                latest_ts = 0

                for _, vinfo in vaults.items():
                    vpath = Path(vinfo.get("path", ""))
                    if vpath.exists():
                        ts = vinfo.get("ts", 0)
                        if ts > latest_ts:
                            latest_ts = ts
                            latest_vault = vpath
                        if any(k in vpath.name.lower() for k in ["coding", "dev", "tech", "brain"]):
                            coding_vault = vpath

                if coding_vault:
                    return coding_vault
                if latest_vault:
                    return latest_vault
            except Exception as exc:
                logger.warning("Failed to parse Obsidian config at %s: %s", c, exc)
    return None


def find_or_create_vault(custom_vault: str = None, dry_run: bool = False, force_prompt: bool = False) -> Path:
    """
    Discovers an existing vault or configures a dedicated directory:
    1. CLI Flag Override (--vault <path>)
    2. Obsidian Global Registry Check
    3. In-Terminal Interactive Prompt / Default (~/TokenBouncer-Vault)
    """
    if custom_vault:
        v = Path(custom_vault).expanduser().resolve()
        if not dry_run:
            v.mkdir(parents=True, exist_ok=True)
            (v / "Agent-ADR").mkdir(parents=True, exist_ok=True)
        print(f"✔ Using custom vault from CLI flag: {v}")
        return v

    force = force_prompt or os.environ.get("TOKENBOUNCER_FORCE_PROMPT") == "1"

    if not force:
        obs_vault = check_obsidian_vault()
        if obs_vault:
            if not dry_run:
                obs_vault.mkdir(parents=True, exist_ok=True)
                (obs_vault / "Agent-ADR").mkdir(parents=True, exist_ok=True)
            print(f"✔ Connected to existing Obsidian vault: {obs_vault}")
            return obs_vault

    default_vault = (Path.home() / "TokenBouncer-Vault").resolve()
    print("-" * 50)
    print("ℹ TokenBouncer Architecture Notes")
    print("TokenBouncer can save architectural decisions (ADRs) as lightweight Markdown notes.")
    print(f"Default directory: {default_vault}")
    print("-" * 50)

    chosen_path = None
    try:
        user_input = input(f"Enter custom path or press ENTER for [{default_vault}]: ").strip()
        if user_input:
            chosen_path = Path(user_input).expanduser().resolve()
        else:
            chosen_path = default_vault
    except (EOFError, KeyboardInterrupt):
        print("\n(Non-interactive environment detected, selecting default)")
        chosen_path = default_vault

    if not dry_run:
        chosen_path.mkdir(parents=True, exist_ok=True)
        (chosen_path / "Agent-ADR").mkdir(parents=True, exist_ok=True)

    print(f"📁 Selected notes directory: {chosen_path}")
    return chosen_path


def save_config(vault_path: Path, dry_run: bool = False):
    """Writes global configuration to ~/.tokenbouncer/config.json and ensures cache is ignored."""
    config_dir = Path.home() / ".tokenbouncer"
    config_file = config_dir / "config.json"

    existing_cfg, err = _safe_load_json(config_file)
    if err:
        print(f"   • ⚠️ {err}. Skipping config update to prevent data loss.")
        return

    payload = dict(existing_cfg)
    payload.update({
        "version": __version__,
        "vault_path": str(vault_path),
        "installed_at": Path(__file__).resolve().as_posix(),
        "permanent_bin": PERMANENT_BIN_DIR.as_posix(),
        "created_by": "TokenBouncer Installer",
        "obsidian_enabled": bool(existing_cfg.get("obsidian_enabled", False)),
        "ollama_enabled": bool(existing_cfg.get("ollama_enabled", False)),
        "band_enabled": bool(existing_cfg.get("band_enabled", False)),
        "auto_update": bool(existing_cfg.get("auto_update", False)),
    })

    new_content = json.dumps(payload, indent=2) + "\n"
    if dry_run:
        print(f"   • [DRY-RUN] Would write config to: {config_file}")
        return

    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        changed, _ = _write_text_with_conditional_backup(config_file, new_content, dry_run=False)
        if changed:
            print(f"   • ✅ Saved configuration to: {config_file}")
        else:
            print(f"   • ℹ️ Configuration already up-to-date: {config_file}")

        # Ensure ~/.tokenbouncer/.gitignore auto-ignores logs and cache
        gitignore_file = config_dir / ".gitignore"
        if not gitignore_file.exists():
            gitignore_file.write_text("# TokenBouncer Cache\nlogs/\ncache/\n", encoding="utf-8")
            print(f"   • ✅ Created auto-ignore file at: {gitignore_file}")
    except Exception as e:
        print(f"   • ⚠️ Failed to save config: {str(e)}")


def get_ide_config_targets() -> dict:
    """Returns dictionary of supported IDE config file paths by platform."""
    home = Path.home()
    targets = {
        "Gemini / Antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "Cursor": home / ".cursor" / "mcp.json",
        "Windsurf": home / ".codeium" / "windsurf" / "mcp_config.json",
        "Claude Code": home / ".claude.json",
    }

    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        targets["Claude Desktop"] = appdata / "Claude" / "claude_desktop_config.json"
        targets["Roo Code / Cline"] = appdata / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "cline_mcp_settings.json"
    elif sys.platform == "darwin":
        targets["Claude Desktop"] = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        targets["Roo Code / Cline"] = home / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "cline_mcp_settings.json"
    else:
        targets["Claude Desktop"] = home / ".config" / "Claude" / "claude_desktop_config.json"
        targets["Roo Code / Cline"] = home / ".config" / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings" / "cline_mcp_settings.json"

    return targets


def inject_mcp_config(config_path: Path, python_exe: str, server_py: str = "", vault_path: str = "", dry_run: bool = False) -> str:
    """Safely backs up (only on change) and injects tokenbouncer MCP server config."""
    existing_data, err = _safe_load_json(config_path)
    if err:
        return f"⚠️ {err}. Skipping."

    if "mcpServers" not in existing_data or not isinstance(existing_data["mcpServers"], dict):
        existing_data["mcpServers"] = {}

    tb_entry = _build_mcp_server_entry(python_exe, vault_path=vault_path)

    existing_data["mcpServers"]["tokenbouncer"] = tb_entry
    new_content = json.dumps(existing_data, indent=2) + "\n"

    if dry_run:
        return f"[DRY-RUN] Would update: {config_path} (Module: tokenbouncer.server)"

    try:
        changed, _ = _write_text_with_conditional_backup(config_path, new_content, dry_run=False)
        if not changed:
            return f"ℹ️ Already up-to-date: {config_path}"
        return f"✅ Injected into: {config_path}"
    except Exception as e:
        return f"⚠️ Failed to write {config_path}: {str(e)}"


def _upsert_hook_event(
    hooks_dict: dict,
    event_name: str,
    marker: str,
    command: str,
    matcher: Optional[str] = None,
) -> None:
    """Idempotently inserts or updates a TokenBouncer hook entry while preserving user hooks."""
    new_entry = {
        "hooks": [
            {
                "type": "command",
                "command": command,
            }
        ]
    }
    if matcher is not None:
        new_entry = {"matcher": matcher, **new_entry}

    existing_entries = hooks_dict.get(event_name, [])
    if not isinstance(existing_entries, list):
        existing_entries = []

    updated_entries = []
    replaced = False
    for entry in existing_entries:
        if marker in json.dumps(entry):
            if not replaced:
                updated_entries.append(new_entry)
                replaced = True
        else:
            updated_entries.append(entry)

    if not replaced:
        updated_entries.append(new_entry)

    hooks_dict[event_name] = updated_entries


def inject_claude_code_hooks(python_exe: str, dry_run: bool = False) -> str:
    """
    Configures native Claude Code PreToolUse, PostToolUse, PostToolUseFailure, PreCompact,
    and UserPromptSubmit hooks in ~/.claude/settings.json using compliant nested hooks schema.
    - Gracefully skips (with a clear warning) when running from an ephemeral uv/uvx cache
      without a permanent `tokenbouncer` CLI on PATH.
    - Aborts cleanly if `tokenbouncer` CLI is not found on PATH (non-uvx installs).
    - Aborts with zero writes/backups if settings.json contains malformed JSON.
    - Creates a UTC timestamped .bak.<UTC> backup ONLY when settings.json actually changes.
    - NEVER sets CLAUDE_AUTOCOMPACT_PCT_OVERRIDE / CLAUDE_CODE_AUTO_COMPACT_WINDOW or SessionStart.
    """
    which_cli = shutil.which("tokenbouncer")
    has_permanent_which = bool(which_cli) and not is_ephemeral_uvx_path(which_cli)
    resolved_argv0_cli = _resolve_permanent_tokenbouncer_cli()
    has_permanent_cli = has_permanent_which or (resolved_argv0_cli is not None)

    if not has_permanent_cli:
        if is_running_in_ephemeral_uvx(python_exe):
            return (
                "⚠️ Skipped: running from ephemeral uvx cache without a permanent 'tokenbouncer' CLI on PATH. "
                "For persistent Claude Code hooks, run `uv tool install tokenbouncer` or `pip install tokenbouncer`."
            )
        return "Aborted: 'tokenbouncer' CLI not found on PATH. Install via pip before registering Claude Code hooks."

    home = Path.home()
    claude_dir = home / ".claude"
    hooks_dir = claude_dir / "hooks"
    settings_file = claude_dir / "settings.json"

    src_hooks_dir = PACKAGE_ROOT / "hooks"
    hook_specs = [
        ("PreToolUse", "Bash", "tokenbouncer_pretooluse", "tokenbouncer_pretooluse.py"),
        ("PostToolUse", "Bash", "tokenbouncer_posttooluse", "tokenbouncer_posttooluse.py"),
        ("PostToolUseFailure", "Bash", "tokenbouncer_posttooluse_failure", "tokenbouncer_posttooluse_failure.py"),
        ("PreCompact", None, "tokenbouncer_precompact", "tokenbouncer_precompact.py"),
        ("UserPromptSubmit", None, "tokenbouncer_userpromptsubmit", "tokenbouncer_userpromptsubmit.py"),
    ]

    for _, _, _, filename in hook_specs:
        if not (src_hooks_dir / filename).exists():
            return f"⚠️ Hook template not found: {src_hooks_dir / filename}"

    # Validate existing settings.json BEFORE copying hooks or creating any backups
    settings_data, err = _safe_load_json(settings_file)
    if err:
        return f"⚠️ {err}. Aborting to prevent data loss."

    if dry_run:
        return f"[DRY-RUN] Would install 5 hooks into {hooks_dir} and update {settings_file}"

    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        for _, _, _, filename in hook_specs:
            shutil.copy2(src_hooks_dir / filename, hooks_dir / filename)

        if "hooks" not in settings_data or not isinstance(settings_data["hooks"], dict):
            settings_data["hooks"] = {}

        for event_name, matcher, marker, filename in hook_specs:
            target_hook = hooks_dir / filename
            hook_cmd = f'"{python_exe}" "{target_hook}"'
            _upsert_hook_event(
                settings_data["hooks"],
                event_name=event_name,
                marker=marker,
                command=hook_cmd,
                matcher=matcher,
            )

        # Strip any legacy tokenbouncer_sessionstart entries while preserving user hooks
        if "SessionStart" in settings_data["hooks"]:
            remaining_sessionstart = [
                entry for entry in settings_data["hooks"].get("SessionStart", [])
                if "tokenbouncer_sessionstart" not in json.dumps(entry)
            ]
            if remaining_sessionstart:
                settings_data["hooks"]["SessionStart"] = remaining_sessionstart
            else:
                del settings_data["hooks"]["SessionStart"]

        new_content = json.dumps(settings_data, indent=2) + "\n"
        changed, _ = _write_text_with_conditional_backup(settings_file, new_content, dry_run=False)
        if not changed:
            return f"ℹ️ Claude Code hooks already up-to-date in {settings_file}"

        return (
            f"✅ Installed PreToolUse, PostToolUse, PostToolUseFailure, PreCompact & UserPromptSubmit hooks "
            f"in {settings_file}"
        )
    except Exception as e:
        return f"⚠️ Failed to install Claude Code hooks: {str(e)}"


def uninstall_claude_code_hooks(dry_run: bool = False) -> str:
    """
    Cleanly removes TokenBouncer Claude Code hook registrations from ~/.claude/settings.json
    and deletes copied tokenbouncer_*.py scripts from ~/.claude/hooks/.
    - Aborts with zero writes/backups if settings.json contains malformed JSON.
    - Preserves all non-TokenBouncer user hooks and settings.
    - Deletes an event key from settings["hooks"] if its array becomes empty.
    """
    home = Path.home()
    claude_dir = home / ".claude"
    hooks_dir = claude_dir / "hooks"
    settings_file = claude_dir / "settings.json"

    hook_markers = (
        "tokenbouncer_pretooluse",
        "tokenbouncer_posttooluse",
        "tokenbouncer_posttooluse_failure",
        "tokenbouncer_precompact",
        "tokenbouncer_userpromptsubmit",
        "tokenbouncer_sessionstart",
    )
    hook_filenames = tuple(f"{marker}.py" for marker in hook_markers)
    hook_events = (
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PreCompact",
        "UserPromptSubmit",
        "SessionStart",
    )

    settings_data, err = _safe_load_json(settings_file)
    if err:
        return f"⚠️ {err}. Aborting to prevent data loss."

    removed_entries = 0
    hooks_dict = settings_data.get("hooks") if isinstance(settings_data, dict) else None
    if isinstance(hooks_dict, dict):
        for event_name in hook_events:
            entries = hooks_dict.get(event_name)
            if not isinstance(entries, list):
                continue
            remaining = [
                entry
                for entry in entries
                if not any(marker in json.dumps(entry) for marker in hook_markers)
            ]
            removed_for_event = len(entries) - len(remaining)
            if removed_for_event > 0:
                removed_entries += removed_for_event
                if not dry_run:
                    if remaining:
                        hooks_dict[event_name] = remaining
                    else:
                        del hooks_dict[event_name]

    script_candidates = []
    seen_scripts = set()
    for filename in hook_filenames:
        candidate = hooks_dir / filename
        if candidate.exists():
            script_candidates.append(candidate)
            seen_scripts.add(candidate.name)
    if hooks_dir.is_dir():
        try:
            for candidate in sorted(hooks_dir.glob("tokenbouncer_*.py")):
                if candidate.name not in seen_scripts and candidate.exists():
                    script_candidates.append(candidate)
                    seen_scripts.add(candidate.name)
        except OSError as exc:
            logger.warning("Failed to list hook scripts in %s: %s", hooks_dir, exc)

    if dry_run:
        if removed_entries == 0 and not script_candidates:
            return f"[DRY-RUN] No TokenBouncer hooks found to remove in {settings_file} or {hooks_dir}"
        return (
            f"[DRY-RUN] Would remove {removed_entries} TokenBouncer hook entry(s) from {settings_file} "
            f"and delete {len(script_candidates)} hook script(s) from {hooks_dir}"
        )

    if removed_entries == 0 and not script_candidates:
        return "ℹ️ No TokenBouncer hooks found to remove"

    try:
        deleted_scripts = 0
        for script_path in script_candidates:
            try:
                script_path.unlink()
                deleted_scripts += 1
            except OSError as exc:
                logger.warning("Failed to delete TokenBouncer hook script %s: %s", script_path, exc)

        if settings_file.exists() and removed_entries > 0:
            new_content = json.dumps(settings_data, indent=2) + "\n"
            _write_text_with_conditional_backup(settings_file, new_content, dry_run=False)

        return (
            f"✅ Removed TokenBouncer Claude Code hooks from {settings_file} "
            f"({removed_entries} entries, {deleted_scripts} scripts)"
        )
    except Exception as exc:
        logger.warning("Failed to uninstall Claude Code hooks: %s", exc)
        return f"⚠️ Failed to uninstall Claude Code hooks: {str(exc)}"


def replace_or_append_rules(existing_text: str, new_rules: str) -> str:
    """
    Safely updates or appends the TokenBouncer rules block wrapped in HTML comment markers
    (`<!-- TOKENBOUNCER:START -->` .. `<!-- TOKENBOUNCER:END -->`) while preserving ALL
    user instructions above and below.
    """
    stripped = new_rules.strip()
    if stripped.startswith(RULES_START_MARKER) and stripped.endswith(RULES_END_MARKER):
        wrapped_block = stripped
    else:
        wrapped_block = f"{RULES_START_MARKER}\n{stripped}\n{RULES_END_MARKER}"

    start_idx = existing_text.find(RULES_START_MARKER)
    end_idx = existing_text.find(RULES_END_MARKER)
    if start_idx != -1 and end_idx != -1 and start_idx < end_idx:
        before = existing_text[:start_idx]
        after = existing_text[end_idx + len(RULES_END_MARKER):]
        result = f"{before}{wrapped_block}{after}"
        return result if result.endswith("\n") else result + "\n"

    legacy_markers = [
        "# 🛡️ Global Instructions — TokenBouncer Execution Contract",
        "# 🛡️ TokenBouncer Contract",
        "## 🛡️ Mandatory Token-Saving Execution Contract (TokenBouncer)",
    ]
    earliest_idx = -1
    for m in legacy_markers:
        idx = existing_text.find(m)
        if idx != -1:
            if earliest_idx == -1 or idx < earliest_idx:
                earliest_idx = idx

    if earliest_idx != -1:
        prefix = existing_text[:earliest_idx].rstrip()
        if prefix:
            return prefix + "\n\n" + wrapped_block + "\n"
        return wrapped_block + "\n"

    if existing_text.strip():
        return existing_text.rstrip() + "\n\n" + wrapped_block + "\n"
    return wrapped_block + "\n"


def get_rules_content() -> str:
    """Returns compact (<250 token) TokenBouncer operational guidelines text."""
    if RULES_TEMPLATE_PATH.exists():
        try:
            with open(RULES_TEMPLATE_PATH, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as exc:
            logger.warning("Could not read RULES_TEMPLATE.md at %s: %s", RULES_TEMPLATE_PATH, exc)

    return """# 🛡️ TokenBouncer v3 Guidelines

Prefer `bouncer_*` first to cut context noise and failure loops:

- **`bouncer_run(command, cwd)`**: Prefer first for finite test, build, lint, typecheck, and CLI search (`pytest`, `eslint`, `tsc`, `vite build`, `npm test`, `git diff`). Logs cache to `#<hash>`; repeat/thrash failures pause before Strike 3 (inspect `#<hash>` or `tokenbouncer reset`). Use the standard terminal for dev servers (`vite preview`).
- **`bouncer_scout(path, scale="structural", cwd=...)`**: Prefer first (with `cwd` or absolute paths) for directories or files over ~150 lines (or unknown size).
- **`bouncer_peek(target, lines=[s, e] | grep="...", cwd=...)`**: Read slices, `grep` matches, or `#<hash>` logs. Native editor tools and direct file reads remain available for small files (~150 lines), targeted edits, CSS/security audits, or when preferred.
- **User bypass:** Prefix `[no-bouncer]` or run `tokenbouncer off`.
"""


def _has_global_rules_installed() -> bool:
    """Returns True if global TokenBouncer rules are already active in Claude Code or Gemini."""
    home = Path.home()
    for path in (home / ".claude" / "CLAUDE.md", home / ".gemini" / "GEMINI.md"):
        try:
            if path.exists() and RULES_START_MARKER in path.read_text(encoding="utf-8"):
                return True
        except Exception as exc:
            logger.warning("Could not check global rules file %s: %s", path, exc)
    return False


def inject_global_rules(dry_run: bool = False, force: bool = False) -> str:
    """Appends or updates TokenBouncer rules block in ~/.gemini/GEMINI.md, Claude Code, Cursor, Windsurf, Cline, and Roo Code."""
    home = Path.home()
    results = []
    rules_text = get_rules_content()

    # 1. Gemini / Antigravity
    gemini_md = home / ".gemini" / "GEMINI.md"
    try:
        current_text = gemini_md.read_text(encoding="utf-8") if gemini_md.exists() else ""
        existed = gemini_md.exists()
        new_text = replace_or_append_rules(current_text, rules_text)
        changed, _ = _write_text_with_conditional_backup(gemini_md, new_text, dry_run=dry_run)
        if not changed and not force:
            results.append(f"ℹ️ Gemini: already up-to-date in {gemini_md}")
        elif dry_run:
            results.append(f"[DRY-RUN] Gemini: would update {gemini_md}")
        else:
            verb = "updated in" if existed else "created"
            results.append(f"✅ Gemini: {verb} {gemini_md}")
    except Exception as e:
        results.append(f"⚠️ Gemini: could not update ({e})")

    # 2. Claude Code Global Instructions (~/.claude/CLAUDE.md)
    claude_dir = home / ".claude"
    if claude_dir.exists():
        claude_md = claude_dir / "CLAUDE.md"
        try:
            existing = claude_md.read_text(encoding="utf-8") if claude_md.exists() else ""
            updated = replace_or_append_rules(existing, rules_text)
            changed, _ = _write_text_with_conditional_backup(claude_md, updated, dry_run=dry_run)
            if not changed and not force:
                results.append(f"ℹ️ Claude Code: already up-to-date in {claude_md}")
            elif dry_run:
                results.append(f"[DRY-RUN] Claude Code: would update {claude_md}")
            else:
                results.append(f"✅ Claude Code: updated in {claude_md}")
        except Exception as e:
            results.append(f"⚠️ Claude Code: could not update ({e})")

    # 3. Cursor Global Rules (~/.cursor/rules)
    cursor_dir = home / ".cursor"
    if cursor_dir.exists():
        cursor_rule = cursor_dir / "rules" / "tokenbouncer.mdc"
        try:
            existing = cursor_rule.read_text(encoding="utf-8") if cursor_rule.exists() else ""
            updated = replace_or_append_rules(existing, rules_text)
            changed, _ = _write_text_with_conditional_backup(cursor_rule, updated, dry_run=dry_run)
            if not changed and not force:
                results.append(f"ℹ️ Cursor: already up-to-date in {cursor_rule}")
            elif dry_run:
                results.append(f"[DRY-RUN] Cursor: would update {cursor_rule}")
            else:
                results.append(f"✅ Cursor: dropped rules into {cursor_rule}")
        except Exception as e:
            results.append(f"⚠️ Cursor: could not write {cursor_rule} ({e})")

    # 4. Windsurf Global Rules (~/.codeium/windsurf/memories)
    windsurf_dir = home / ".codeium" / "windsurf"
    if windsurf_dir.exists():
        ws_rules = windsurf_dir / "memories" / "global_rules.md"
        try:
            existing = ws_rules.read_text(encoding="utf-8") if ws_rules.exists() else ""
            updated = replace_or_append_rules(existing, rules_text)
            changed, _ = _write_text_with_conditional_backup(ws_rules, updated, dry_run=dry_run)
            if not changed and not force:
                results.append(f"ℹ️ Windsurf: already active in {ws_rules}")
            elif dry_run:
                results.append(f"[DRY-RUN] Windsurf: would update {ws_rules}")
            else:
                results.append(f"✅ Windsurf: updated in {ws_rules}")
        except Exception as e:
            results.append(f"⚠️ Windsurf: could not update ({e})")

    # 5. Cline & Roo Code Global Rules
    client_rules_targets = [
        ("Cline", home / "Documents" / "Cline" / "Rules" / "tokenbouncer.md"),
        ("Roo Code", home / ".roo" / "rules" / "tokenbouncer.md")
    ]

    for name, target_file in client_rules_targets:
        if target_file.parent.exists():
            try:
                existing = target_file.read_text(encoding="utf-8") if target_file.exists() else ""
                updated = replace_or_append_rules(existing, rules_text)
                changed, _ = _write_text_with_conditional_backup(target_file, updated, dry_run=dry_run)
                if dry_run:
                    results.append(f"[DRY-RUN] Would inject rules into {target_file}")
                elif not changed and not force:
                    results.append(f"ℹ️ {name}: already up-to-date in {target_file}")
                else:
                    results.append(f"✅ {name}: dropped rule file into {target_file}")
            except Exception as e:
                results.append(f"⚠️ {name}: failed to write {target_file} ({e})")
        else:
            results.append(f"ℹ️ {name}: rule dir not found ({target_file.parent})")

    return "\n   • ".join(results)


def print_restart_banner():
    """Prints a high-visibility terminal alert reminding users to restart their IDEs."""
    banner = """
╔══════════════════════════════════════════════════════════════════════════════╗
║                                                                              ║
║   ⚠️   IMPORTANT: COMPLETE RESTART REQUIRED TO ACTIVATE TOKENBOUNCER   ⚠️   ║
║                                                                              ║
║   Your AI client (Claude Desktop, Cursor, VS Code / Cline, Windsurf)         ║
║   CANNOT detect new MCP tools while running.                                 ║
║                                                                              ║
║   1. COMPLETELY QUIT your AI client / IDE.                                   ║
║      • Windows : Right-click tray icon -> Quit / Exit (do not just minimize) ║
║      • macOS   : Press Cmd+Q or select App -> Quit from the menu bar         ║
║      • Linux   : Kill running background client instances                    ║
║                                                                              ║
║   2. RE-OPEN your AI client / IDE.                                           ║
║      TokenBouncer will connect automatically with 0-config protection.       ║
║                                                                              ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""
    print(banner)


def run_install(dry_run: bool = False, custom_vault: str = None, force_prompt: bool = False) -> int:
    """Main installation execution routine."""
    print("=" * 78)
    print(f"🛡️  TOKENBOUNCER — 1-CLICK CROSS-PLATFORM INSTALLER (v{__version__})")
    print("=" * 78)

    # 1. Resolve active Python interpreter (preserving .venv on PEP 668 systems)
    python_exe = resolve_base_python()
    print(f"• Python Interpreter      : {python_exe}")

    # 2. Relocate to permanent bin dir (immune to Downloads folder deletion)
    if dry_run:
        server_py = str(PERMANENT_SERVER_PATH)
        print(f"• Permanent Relocation    : [DRY-RUN] Would copy runtime to {PERMANENT_BIN_DIR}")
        print(f"• Target Server Location  : {server_py}")
    else:
        print("📁 Relocating runtime to permanent user directory:")
        server_path = relocate_to_permanent_bin(dry_run=False)
        server_py = str(server_path)
        print(f"   • ✅ Runtime relocated to: {PERMANENT_BIN_DIR}")
        print(f"   • ✅ Permanent Server    : {server_py}")
    print()

    # 3. Pip install local CLI into active Python environment (source checkouts only)
    if not dry_run:
        print("📦 Checking TokenBouncer CLI installation:")
        if (PERMANENT_BIN_DIR / "pyproject.toml").exists():
            try:
                pip_res = subprocess.run(
                    [python_exe, "-m", "pip", "install", "-e", str(PERMANENT_BIN_DIR)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if pip_res.returncode == 0:
                    print("   • ✅ CLI installed (`tokenbouncer` command on PATH)")
                else:
                    pip_err = (pip_res.stderr or pip_res.stdout or "").strip()
                    logger.warning("pip install -e %s exited with %s: %s", PERMANENT_BIN_DIR, pip_res.returncode, pip_err[:200])
                    print(f"   • ⚠️ Note on pip install: {pip_err[:150]}")
            except Exception as e:
                logger.warning("Could not run pip install with %s: %s", python_exe, e)
                print(f"   • ⚠️ Could not run pip install: {e}")
        else:
            print("   • ℹ️ Installed from wheel/package; skipping editable source reinstall.")
        if is_running_in_ephemeral_uvx(python_exe):
            print(
                "   • 💡 Running from ephemeral uvx cache. For a permanent install (and Claude Code hooks), "
                "run `uv tool install tokenbouncer` or `pip install tokenbouncer`."
            )
        print()

        # 3b. Verify target Python can actually import tokenbouncer BEFORE mutating any IDE configs, hooks, or rules
        import_ok, import_err = verify_python_import(python_exe)
        if not import_ok:
            logger.warning("Aborting install: %s cannot import tokenbouncer: %s", python_exe, import_err)
            print(
                f"❌ Verification failed: {python_exe} cannot import `tokenbouncer`.\n"
                f"   Detail: {import_err}\n"
                "   Aborting BEFORE modifying any IDE MCP configs, hooks, or global rules.\n"
                "   Fix: Install TokenBouncer inside a virtual environment (e.g. `./install.sh` or `pip install -e .`) and retry."
            )
            return 1

    # 4. Discover or create vault
    vault = find_or_create_vault(custom_vault, dry_run=dry_run, force_prompt=force_prompt)
    print(f"📁 Active Second Brain Vault : {vault}")
    print()

    # 5. Persist to .tokenbouncer/config.json
    print("💾 Persisting Configuration:")
    save_config(vault, dry_run=dry_run)
    print()

    # 6. Inject IDE Configs
    print("⚙️  Configuring IDE MCP Servers & Native Hooks:")
    targets = get_ide_config_targets()
    for ide_name, path in targets.items():
        if path.parent.exists() or "Gemini" in ide_name or "Cursor" in ide_name:
            res = inject_mcp_config(path, python_exe, server_py, str(vault), dry_run=dry_run)
            print(f"   • {ide_name.ljust(22)}: {res}")
        else:
            print(f"   • {ide_name.ljust(22)}: ℹ️ Not installed ({path.parent} not found)")

    # 7. Configure Claude Code Native Hooks
    hook_res = inject_claude_code_hooks(python_exe, dry_run=dry_run)
    print(f"   • Claude Code Hooks     : {hook_res}")
    print()

    hook_aborted = (not dry_run) and (
        hook_res.startswith("Aborted:")
        or "Aborting" in hook_res
        or "Malformed JSON" in hook_res
    )

    # 8. Inject Global Contract
    print("📜 Enforcing Global Agent Rules:")
    rule_res = inject_global_rules(dry_run=dry_run)
    print(f"   • {rule_res}")
    print()

    # 9. Configure Tracked Git Hooks in repo if git is present
    try:
        git_dir = PROJECT_ROOT / ".git"
        if git_dir.exists() and (PROJECT_ROOT / ".githooks").exists():
            if not dry_run:
                subprocess.run(
                    ["git", "config", "core.hooksPath", ".githooks"],
                    cwd=str(PROJECT_ROOT),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                )
                if sys.platform != "win32":
                    # Zip downloads / some clones drop the executable bit; git silently skips non-executable hooks
                    for hook in (PROJECT_ROOT / ".githooks").iterdir():
                        hook.chmod(hook.stat().st_mode | 0o111)
                print("   • Git Hooks             : ✅ Configured core.hooksPath -> .githooks (pre-commit, pre-push)")
                # Lets the updater find this checkout even when running from ~/.tokenbouncer/bin
                (PERMANENT_BIN_DIR.parent / "source_repo.txt").write_text(str(PROJECT_ROOT), encoding="utf-8")
            else:
                print("   • Git Hooks             : [DRY-RUN] Would configure core.hooksPath -> .githooks")
    except Exception as exc:
        logger.warning("Could not configure tracked git hooks: %s", exc)

    # 10. Render Visual ROI Dashboard
    if not dry_run:
        print("📊 Updating Visual ROI Dashboard:")
        try:
            from tokenbouncer.dashboard import update_dashboard
            cwd_now = Path.cwd().resolve()
            has_local_project = (cwd_now / ".git").exists() or (cwd_now / "pyproject.toml").exists()
            dash_out_dir = None if has_local_project else (Path.home() / ".tokenbouncer")
            dash_path = update_dashboard(output_dir=dash_out_dir) if dash_out_dir is not None else update_dashboard()
            print(f"   • ✅ Dashboard ready: file://{dash_path}")
        except Exception as e:
            print(f"   • ℹ️ Dashboard note: {e}")
        print()

    if hook_aborted:
        print("❌ Installation incomplete: Claude Code hook registration aborted.")
        return 1

    # 11. Display loud restart banner and clear Option B hook scope note
    print(
        "ℹ️  Global MCP tools are now active across all workspaces. "
        "Claude Code Bash lifecycle hooks activate automatically in any repo initialized with "
        "`tokenbouncer init` (or across all repos if you set `TOKENBOUNCER_ALL_PROJECTS=1`)."
    )
    print_restart_banner()
    return 0


def init_project(
    target_dir: Optional[Path] = None,
    shared: bool = False,
    dry_run: bool = False,
    update_rules: bool = True,
    force_workspace_rules: bool = False,
) -> int:
    """
    Initializes TokenBouncer for the active workspace:
    1. Validates existing JSON manifests (.mcp.json, .tokenbouncer/config.json) without data loss.
    2. Creates .tokenbouncer/ with clean zero-state stats.json.
    3. Stealth Git Ignore: Writes .tokenbouncer/, Dashboard.html and .mcp.json to .git/info/exclude (or .gitignore if --shared).
    4. Project MCP Manifest: Creates/updates .mcp.json with conditional backup.
    5. Project Rules: Adds AGENTS.md rule block unless global rules are already active (or force_workspace_rules=True).
    6. Clean Zero-State Dashboard: Generates local Dashboard.html from zero-state template.
    """
    target = Path.cwd().resolve() if target_dir is None else target_dir.resolve()
    print("=" * 70)
    print(f"🛡️ Initializing TokenBouncer in Workspace: {target}")
    print("=" * 70)

    tb_dir = target / ".tokenbouncer"
    mcp_json_file = target / ".mcp.json"
    workspace_cfg_file = tb_dir / "config.json"

    # Pre-validate existing JSON files BEFORE any mutations or backups
    if workspace_cfg_file.exists():
        _, cfg_err = _safe_load_json(workspace_cfg_file)
        if cfg_err:
            print(f"   • Workspace Config      : ❌ {cfg_err}. Aborting to prevent data loss.")
            return 1

    mcp_data, mcp_err = _safe_load_json(mcp_json_file)
    if mcp_err:
        print(f"   • Project MCP Manifest  : ❌ {mcp_err}. Aborting to prevent data loss.")
        return 1

    # 1. Initialize .tokenbouncer/ directory and stats.json
    stats_file = tb_dir / "stats.json"
    if not dry_run:
        tb_dir.mkdir(parents=True, exist_ok=True)
        if not stats_file.exists():
            zero_stats = {
                "chars_in": 0,
                "chars_out": 0,
                "calls": 0,
                "lifetime_tokens_saved": 0,
                "lifetime_calls": 0,
                "estimated_usd_saved": 0.0,
                "blocked_loops": 0,
                "est_time_saved_seconds": 0,
                "recent_events": []
            }
            with open(stats_file, "w", encoding="utf-8") as f:
                json.dump(zero_stats, f, indent=2)
    print("   • Workspace Cache       : ✅ Initialized .tokenbouncer/ with zero-state metrics")

    # 2. Stealth Git Ignore vs Shared Git Ignore
    git_dir = target / ".git"
    # .mcp.json holds machine-specific absolute interpreter paths, so it must never be committed either
    exclude_entries = [".tokenbouncer/", "Dashboard.html", ".mcp.json"]
    if not shared and git_dir.is_dir():
        info_dir = git_dir / "info"
        exclude_file = info_dir / "exclude"
        if not dry_run:
            info_dir.mkdir(parents=True, exist_ok=True)
            existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
            to_add = [e for e in exclude_entries if e not in existing]
            if to_add:
                with open(exclude_file, "a", encoding="utf-8") as f:
                    f.write("\n# TokenBouncer local workspace files (stealth ignore)\n" + "\n".join(to_add) + "\n")
        print(f"   • Stealth Git Exclude   : ✅ Configured in {exclude_file}")
    else:
        gitignore_file = target / ".gitignore"
        if not dry_run:
            existing = gitignore_file.read_text(encoding="utf-8") if gitignore_file.exists() else ""
            to_add = [e for e in exclude_entries if e not in existing]
            if to_add:
                with open(gitignore_file, "a", encoding="utf-8") as f:
                    f.write("\n# TokenBouncer local workspace files\n" + "\n".join(to_add) + "\n")
        print(f"   • Shared Git Ignore     : ✅ Configured in {gitignore_file}")

    # 3. Project MCP Manifest (.mcp.json) with conditional backup
    python_exe = sys.executable
    ephemeral_uvx = is_running_in_ephemeral_uvx(python_exe)

    if "mcpServers" not in mcp_data or not isinstance(mcp_data["mcpServers"], dict):
        mcp_data["mcpServers"] = {}

    mcp_data["mcpServers"]["tokenbouncer"] = _build_mcp_server_entry(python_exe)

    mcp_content = json.dumps(mcp_data, indent=2) + "\n"
    changed, _ = _write_text_with_conditional_backup(mcp_json_file, mcp_content, dry_run=dry_run)
    if dry_run:
        print(f"   • Project MCP Manifest  : [DRY-RUN] Would update {mcp_json_file}")
    elif changed:
        print(f"   • Project MCP Manifest  : ✅ Configured {mcp_json_file} (Claude Code / Cursor ready)")
    else:
        print(f"   • Project MCP Manifest  : ℹ️ Already up-to-date: {mcp_json_file}")
    if ephemeral_uvx:
        print(
            "   • 💡 uvx Notice          : Wrote stable `uvx --from tokenbouncer tokenbouncer serve` MCP command. "
            "For permanent installs, run `uv tool install tokenbouncer` or `pip install tokenbouncer`."
        )

    # 4. Project Rules (AGENTS.md) — single-scope default skips duplicate workspace rules when global rules exist
    agents_file = target / "AGENTS.md"
    rules_text = get_rules_content()
    if not update_rules:
        print(f"   • Agent Guardrails      : ℹ️ Skipped {agents_file} update")
    elif not force_workspace_rules and _has_global_rules_installed():
        print(
            "   • Agent Guardrails      : ℹ️ Global TokenBouncer rules already active "
            "(skipping workspace AGENTS.md to avoid duplicate rule loading)"
        )
    else:
        try:
            existed = agents_file.exists()
            existing = agents_file.read_text(encoding="utf-8") if existed else ""
            updated = replace_or_append_rules(existing, rules_text)
            changed, _ = _write_text_with_conditional_backup(agents_file, updated, dry_run=dry_run)
            if dry_run:
                print(f"   • Agent Guardrails      : [DRY-RUN] Would update {agents_file}")
            elif changed:
                verb = "Updated rules in" if existed else "Created"
                print(f"   • Agent Guardrails      : ✅ {verb} {agents_file}")
            else:
                print(f"   • Agent Guardrails      : ℹ️ Already up-to-date in {agents_file}")
        except Exception as e:
            print(f"   • Agent Guardrails      : ⚠️ Failed to update {agents_file} ({e})")

    # 5. Zero-State Dashboard
    if not dry_run:
        try:
            from tokenbouncer.dashboard import update_dashboard
            dash_path = update_dashboard()
            print(f"   • Visual Dashboard      : ✅ Generated {dash_path}")
        except Exception as e:
            print(f"   • Visual Dashboard      : ℹ️ {e}")

    print("=" * 70)
    print("🎉 Workspace Initialized! Project-local MCP (.mcp.json) is ready with zero global edits.")
    print("   Optional: run `tokenbouncer init --global` to also register global IDE MCP configs & Claude Code Bash hooks.")
    print("=" * 70)
    return 0


def main():
    parser = argparse.ArgumentParser(description="TokenBouncer 1-Click Cross-Platform Installer")
    parser.add_argument("--dry-run", action="store_true", help="Simulate installation without making file modifications")
    parser.add_argument("--vault", type=str, default=None, help="Custom Second Brain / Obsidian vault path")
    parser.add_argument("--prompt", action="store_true", help="Force interactive prompt even if vault is detected")
    args = parser.parse_args()

    return run_install(dry_run=args.dry_run, custom_vault=args.vault, force_prompt=args.prompt)


if __name__ == "__main__":
    sys.exit(main())
