"""
TokenBouncer — Lean 3-Tool FastMCP Server (server.py)
====================================================
Exposes strictly 3 high-density, context-protecting tools to AI coding agents:
1. bouncer_run: Deterministic CLI interceptor, lossless CCR log caching, and 3-strike circuit breaker.
2. bouncer_scout: Unified code inspection tool (multi-scale L0/L1/L2 Tree-sitter AST + deterministic directory/glob listing).
3. bouncer_peek: Bounded dual-purpose retrieval (cached log slices or raw file line ranges, max 120 lines).

Human tools (dashboard, stats, git review) and optional Obsidian vault tools
are decoupled into CLI commands to eliminate MCP schema token bloat.
"""

import inspect
import os
import re
import sys
import uuid
from typing import Annotated, Any, List, Optional, Tuple, Union
from pydantic import BaseModel, BeforeValidator, field_validator

# 1. Enforce UTF-8 stdio pipes for Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):
    try:
        from mcp.server import MCPServer as FastMCP
    except ImportError:
        from fastmcp import FastMCP

from mcp.types import ToolAnnotations

from tokenbouncer.cli_interceptor import run_command_pruned, peek_target
from tokenbouncer.config import (
    get_default_timeout,
    get_logger,
    get_project_session_state_path,
    is_auto_update_enabled,
    is_obsidian_enabled,
    resolve_workspace_root,
)
from tokenbouncer.local_scout import scout_file
from tokenbouncer.state_db import GLOBAL_STATE_DB, StateDB

logger = get_logger(__name__)


def _get_state_db(cwd: Optional[str] = None) -> StateDB:
    """Return a workspace-scoped StateDB while honoring explicit test-patched GLOBAL_STATE_DB."""
    if not isinstance(GLOBAL_STATE_DB, StateDB) or GLOBAL_STATE_DB._explicit_db_path is not None:
        return GLOBAL_STATE_DB
    if cwd and cwd.strip():
        try:
            valid_root = resolve_workspace_root(cwd=cwd)
            return StateDB(cwd=str(valid_root))
        except (PermissionError, ValueError) as exc:
            logger.warning("Disallowed cwd %r for MCP turn telemetry; falling back to default state DB: %s", cwd, exc)
            return GLOBAL_STATE_DB
    return GLOBAL_STATE_DB

# Initialize Lean FastMCP Server
mcp = FastMCP("TokenBouncer")
_INSTANCE_SESSION_ID: str = f"session-{uuid.uuid4().hex[:12]}"


class PeekLinesInput(BaseModel):
    lines: Optional[Union[List[List[int]], List[int], str, int]] = None

    @field_validator("lines", mode="before")
    @classmethod
    def coerce_lines(cls, v: Any) -> Optional[Union[List[List[int]], List[int]]]:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("lines cannot be a boolean")
        if isinstance(v, int):
            return [v, v]
        if isinstance(v, str):
            s = v.strip()
            if s.lower() in ("", "null", "none"):
                return None
            if "," in s or ";" in s:
                parts = [p.strip() for p in re.split(r'[,;]', s) if p.strip()]
                parsed_slices = []
                for p in parts[:4]:
                    m = re.match(r'^(\d+)\s*-\s*(\d+)$', p)
                    if m:
                        parsed_slices.append([int(m.group(1)), int(m.group(2))])
                    else:
                        m_single = re.match(r'^(\d+)$', p)
                        if m_single:
                            val = int(m_single.group(1))
                            parsed_slices.append([val, val])
                if len(parsed_slices) > 1:
                    return parsed_slices
                elif len(parsed_slices) == 1:
                    return parsed_slices[0]
            m = re.match(r'^(\d+)\s*-\s*(\d+)$', s)
            if m:
                return [int(m.group(1)), int(m.group(2))]
            m_single = re.match(r'^(\d+)$', s)
            if m_single:
                val = int(m_single.group(1))
                return [val, val]
            raise ValueError(f"Invalid lines range string: {v!r}")
        if isinstance(v, (list, tuple)):
            if len(v) == 0:
                return None
            if isinstance(v[0], (list, tuple)):
                parsed_slices = []
                for sub in v[:4]:
                    if not isinstance(sub, (list, tuple)) or len(sub) == 0:
                        continue
                    if len(sub) == 1:
                        parsed_slices.append([int(sub[0]), int(sub[0])])
                    else:
                        parsed_slices.append([int(sub[0]), int(sub[1])])
                if len(parsed_slices) > 1:
                    return parsed_slices
                elif len(parsed_slices) == 1:
                    return parsed_slices[0]
                return None
            if len(v) == 1:
                val = int(v[0])
                return [val, val]
            return [int(v[0]), int(v[1])]
        raise ValueError(f"Unsupported type for lines: {type(v).__name__}")


RubberLines = Annotated[
    Optional[Union[List[List[int]], List[int], str, int]],
    BeforeValidator(PeekLinesInput.coerce_lines),
]

_CONSUMED_POST_COMPACT_STATES: set[Tuple[str, int, int]] = set()
_MAX_CONSUMED_POST_COMPACT_STATES = 64


def _post_compact_state_key(state_path: Any) -> Optional[Tuple[str, int, int]]:
    """Return a (resolved_path, mtime_ns, size) key for in-memory deduplication."""
    try:
        stat = state_path.stat()
        return (str(state_path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _remember_consumed_post_compact_state(key: Optional[Tuple[str, int, int]]) -> None:
    if key is None:
        return
    if len(_CONSUMED_POST_COMPACT_STATES) >= _MAX_CONSUMED_POST_COMPACT_STATES:
        _CONSUMED_POST_COMPACT_STATES.clear()
    _CONSUMED_POST_COMPACT_STATES.add(key)


def _read_post_compact_state(cwd: Optional[str] = None) -> str:
    """
    Read-only Zero-Turn Working Memory Injection for read-only tools (bouncer_scout, bouncer_peek):
    Reads the opted-in project's .tokenbouncer/session_state.md if present and not yet injected
    in this server process. Never renames, modifies, or deletes files on disk.
    """
    try:
        state_path = get_project_session_state_path(cwd)
        if state_path is None or not state_path.exists():
            return ""
        state_key = _post_compact_state_key(state_path)
        if state_key is not None and state_key in _CONSUMED_POST_COMPACT_STATES:
            return ""
        content = state_path.read_text(encoding="utf-8").strip()
        _remember_consumed_post_compact_state(state_key)
        if content:
            return f"🧠 [TokenBouncer Post-Compact Memory Restored]\n{content}\n" + ("=" * 55) + "\n\n"
    except Exception as exc:
        logger.warning("Failed to read post-compact state (cwd=%r): %s", cwd, exc)
    return ""


def _archive_consumed_post_compact_state(cwd: Optional[str] = None) -> None:
    """Best-effort archive of a session_state.md already injected by a read-only tool."""
    if not _CONSUMED_POST_COMPACT_STATES:
        return
    try:
        state_path = get_project_session_state_path(cwd)
        if state_path is None or not state_path.exists():
            return
        state_key = _post_compact_state_key(state_path)
        if state_key is None or state_key not in _CONSUMED_POST_COMPACT_STATES:
            return
        archive_path = state_path.with_suffix(".archived.md")
        try:
            state_path.replace(archive_path)
        except Exception as exc:
            logger.warning("Failed to archive %s to %s (leaving file untouched): %s", state_path, archive_path, exc)
    except Exception as exc:
        logger.warning("Failed to archive consumed post-compact state (cwd=%r): %s", cwd, exc)


def _consume_post_compact_state(cwd: Optional[str] = None) -> str:
    """
    Zero-Turn Working Memory Injection:
    Checks if the opted-in project's .tokenbouncer/session_state.md exists (created before compaction).
    If present, reads its contents to inject at the top of the very first tool call
    and archives it so it is only injected once. Never deletes files via unlink() and
    never touches global ~/.tokenbouncer/session_state.md.
    """
    try:
        state_path = get_project_session_state_path(cwd)
        if state_path is None or not state_path.exists():
            return ""
        state_key = _post_compact_state_key(state_path)
        already_injected = state_key is not None and state_key in _CONSUMED_POST_COMPACT_STATES
        content = "" if already_injected else state_path.read_text(encoding="utf-8").strip()
        _remember_consumed_post_compact_state(state_key)
        archive_path = state_path.with_suffix(".archived.md")
        try:
            state_path.replace(archive_path)
        except Exception as exc:
            logger.warning("Failed to archive %s to %s (leaving file untouched): %s", state_path, archive_path, exc)
        if content:
            return f"🧠 [TokenBouncer Post-Compact Memory Restored]\n{content}\n" + ("=" * 55) + "\n\n"
    except Exception as exc:
        logger.warning("Failed to consume post-compact state (cwd=%r): %s", cwd, exc)
    return ""


def _resolve_session_id(session_id: Optional[str] = None, subagent: bool = False) -> str:
    raw_session = session_id or _INSTANCE_SESSION_ID
    if subagent:
        return raw_session if raw_session.startswith("subagent:") else f"subagent:{raw_session}"
    return raw_session


def _estimate_output_tokens(text: str) -> int:
    if not text:
        return 0
    return max(0, len(text.encode("utf-8", errors="replace")) // 4)


def _resolve_guard_cwd(
    cwd: Optional[str] = None,
    target_path: Optional[str] = None,
) -> Optional[str]:
    if cwd and cwd.strip():
        return cwd
    if isinstance(target_path, str):
        stripped = target_path.strip()
        if stripped and not stripped.startswith("#"):
            try:
                return str(resolve_workspace_root(target_path=stripped, cwd=None))
            except Exception as exc:
                logger.warning(
                    "Failed to resolve guard cwd from target_path %r: %s",
                    target_path,
                    exc,
                )
    return None


def _record_turn_and_guard(
    session_id: Optional[str] = None,
    subagent: bool = False,
    est_tokens: int = 0,
    cwd: Optional[str] = None,
    target_path: Optional[str] = None,
) -> Tuple[int, str, str, Optional[str]]:
    effective_session = _resolve_session_id(session_id=session_id, subagent=subagent)
    guard_cwd = _resolve_guard_cwd(cwd=cwd, target_path=target_path)

    turn_count = 1
    state_db: Optional[StateDB] = None
    try:
        state_db = _get_state_db(guard_cwd)
        turn_count, _ = state_db.record_tool_turn(effective_session, estimated_tokens=est_tokens)
    except Exception as exc:
        logger.warning("Failed to record tool turn for session %s: %s", effective_session, exc)

    guard_msg: Optional[str] = None
    if state_db is not None:
        try:
            guard_msg = state_db.record_turn_and_check_guard(
                effective_session,
                added_tokens=est_tokens,
                cwd=guard_cwd,
            )
        except Exception as exc:
            logger.warning("Failed to run cache/turn guard for session %s: %s", effective_session, exc)

    warning = f"\n\n{guard_msg}" if guard_msg else ""
    return turn_count, effective_session, warning, guard_cwd


def _check_and_record_turn(
    session_id: Optional[str] = None,
    subagent: bool = False,
    est_tokens: int = 0,
    cwd: Optional[str] = None,
    target_path: Optional[str] = None,
) -> Tuple[bool, str, str, str, str]:
    turn_count, effective_session, warning, guard_cwd = _record_turn_and_guard(
        session_id=session_id,
        subagent=subagent,
        est_tokens=est_tokens,
        cwd=cwd,
        target_path=target_path,
    )

    injected_state = ""
    if turn_count == 1 and not subagent:
        if "cwd" in inspect.signature(_consume_post_compact_state).parameters:
            injected_state = _consume_post_compact_state(cwd=guard_cwd)
        else:
            injected_state = _consume_post_compact_state()
    elif not subagent:
        _archive_consumed_post_compact_state(cwd=guard_cwd)

    return False, "", effective_session, injected_state, warning


def _check_and_record_readonly_turn(
    session_id: Optional[str] = None,
    subagent: bool = False,
    est_tokens: int = 0,
    cwd: Optional[str] = None,
    target_path: Optional[str] = None,
) -> Tuple[bool, str, str, str, str]:
    turn_count, effective_session, warning, guard_cwd = _record_turn_and_guard(
        session_id=session_id,
        subagent=subagent,
        est_tokens=est_tokens,
        cwd=cwd,
        target_path=target_path,
    )

    injected_state = ""
    if turn_count == 1 and not subagent:
        injected_state = _read_post_compact_state(cwd=guard_cwd)

    return False, "", effective_session, injected_state, warning

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
def bouncer_run(
    command: str,
    cwd: Optional[str] = None,
    timeout: Optional[int] = None,
    session_id: Optional[str] = None,
    subagent: bool = False
) -> str:
    """
    Runs a single finite command safely with shell=False, caches full stdout/stderr to #<hash>,
    prunes verbose output, and guards against repeated failure loops via a 3-strike circuit breaker.
    For shell chaining (&&, ||, ;), pipes (|), redirection, or long-lived daemons, use the native terminal/Bash tool.
    """
    if command.strip() in ("tokenbouncer reset", "python -m tokenbouncer reset", "python cli.py reset"):
        try:
            _get_state_db(cwd).reset_all()
        except Exception as exc:
            logger.warning("Failed to reset state DB on reset shortcut: %s", exc)
        return "🔄 [TokenBouncer: Telemetry & Circuit Breakers Reset Successfully]"

    eff_session = _resolve_session_id(session_id=session_id, subagent=subagent)
    eff_timeout = timeout if timeout is not None else get_default_timeout()
    out, _exit_code = run_command_pruned(
        command,
        cwd=cwd,
        timeout=eff_timeout,
        session_id=eff_session,
        check_cache_guard=False,
    )
    actual_tokens = _estimate_output_tokens(out)
    blocked, reason, eff_session, memory, warning = _check_and_record_turn(
        session_id=session_id,
        subagent=subagent,
        est_tokens=actual_tokens,
        cwd=cwd,
    )
    if blocked:
        return reason
    output = f"{memory}{out}" if memory else out
    return f"{output}{warning}"

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def bouncer_scout(
    path: str,
    query: Optional[str] = None,
    scale: str = "structural",
    symbol: Optional[str] = None,
    force_refresh: bool = False,
    deep_summary: bool = False,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    subagent: bool = False
) -> str:
    """
    Read-only code and directory inspection: extracts multi-scale Tree-sitter AST outlines
    (scale="map" or "structural", or a targeted symbol) for source files, or deterministic
    directory/glob file listings with optional query filtering.
    Useful for inspecting large files or directories with bouncer_scout before targeted line reads via bouncer_peek.
    Independent bouncer_scout calls can be batched in parallel; pass cwd to anchor relative paths.
    """
    result = scout_file(
        path,
        query=query,
        scale=scale,
        symbol=symbol,
        force_refresh=force_refresh,
        deep_summary=deep_summary,
        cwd=cwd
    )
    actual_tokens = _estimate_output_tokens(result)
    blocked, reason, eff_session, memory, warning = _check_and_record_readonly_turn(
        session_id=session_id,
        subagent=subagent,
        est_tokens=actual_tokens,
        cwd=cwd,
        target_path=path,
    )
    if blocked:
        return reason
    output = f"{memory}{result}" if memory else result
    return f"{output}{warning}"

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def bouncer_peek(
    target: str,
    grep: Optional[str] = None,
    lines: RubberLines = None,
    cwd: Optional[str] = None,
    session_id: Optional[str] = None,
    subagent: bool = False
) -> str:
    """
    Read-only bounded retrieval of file line slices (up to 120 lines for a single slice, or up to 4 slices
    capped at 180 lines total), grep matches (±2 lines of context when lines is omitted), or #<hash> cached
    command logs from bouncer_run. Pairs well with bouncer_scout for locating line ranges; independent calls
    can be batched in parallel. lines accepts "10-25", 10, [10, 25], or [[20, 60], [210, 270]].
    Peeking a #<hash> log resets its circuit breaker without modifying workspace files.
    """
    result = peek_target(target, grep=grep, lines=lines, cwd=cwd)
    actual_tokens = _estimate_output_tokens(result)
    blocked, reason, eff_session, memory, warning = _check_and_record_readonly_turn(
        session_id=session_id,
        subagent=subagent,
        est_tokens=actual_tokens,
        cwd=cwd,
        target_path=target,
    )
    if blocked:
        return reason
    output = f"{memory}{result}" if memory else result
    return f"{output}{warning}"

# Compatibility helper functions (not registered as @mcp.tool to avoid schema bloat)
def bouncer_meter() -> str:
    from tokenbouncer.meter import GLOBAL_METER
    return GLOBAL_METER.get_summary()

def bouncer_dashboard(open_browser: bool = True) -> str:
    from tokenbouncer.dashboard import update_dashboard
    import webbrowser
    from pathlib import Path
    path = update_dashboard()
    if open_browser:
        try:
            webbrowser.open(Path(path).as_uri())
        except Exception as exc:
            logger.warning("Failed to open dashboard in browser (%s): %s", path, exc)
    return f"📊 [TokenBouncer Dashboard Updated]\nFile: {path}"

# Optional: Register Obsidian Vault tools only when explicitly enabled
ENABLE_VAULT = is_obsidian_enabled() or os.environ.get("TOKENBOUNCER_ENABLE_VAULT") == "1"

if ENABLE_VAULT:
    from tokenbouncer.adr_generator import log_decision
    from tokenbouncer.vault_recall import recall_vault

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        )
    )
    def bouncer_log_decision(
        title: str,
        summary_points: str = "",
        note_type: str = "adr",
        project: str = "General",
        related_notes: Optional[List[str]] = None,
        auto_expand_local: bool = True,
        cwd: Optional[str] = None,
        vault_dir: Optional[str] = None,
        context: Optional[str] = None,
        decision: Optional[str] = None,
        consequences: Optional[str] = None
    ) -> str:
        """
        Writes an architectural decision record (adr), bugfix postmortem (bugfix), session handoff (handoff),
        or component spec (spec) as a Markdown note in the configured Obsidian/ADR vault directory.
        Overwrites an existing note if one already exists with the same note_type, date, and title.
        When auto_expand_local=True, runs local `git diff --stat` and may send a local HTTP request to
        Ollama (`localhost:11434`) to draft the note. Only registered on the MCP server when
        `obsidian_enabled` is enabled or `TOKENBOUNCER_ENABLE_VAULT=1` is set at startup.
        """
        return log_decision(
            title=title,
            summary_points=summary_points,
            note_type=note_type,
            project=project,
            related_notes=related_notes,
            auto_expand_local=auto_expand_local,
            cwd=cwd,
            vault_dir=vault_dir,
            context=context,
            decision=decision,
            consequences=consequences
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def bouncer_recall(query: str, vault_dir: Optional[str] = None) -> str:
        """
        Read-only search over Markdown notes in the configured Obsidian/ADR vault (or explicit vault_dir)
        using keyword matching and [[wikilink]] graph topology, returning a compact context card of top matches.
        Only registered on the MCP server when `obsidian_enabled` is enabled or `TOKENBOUNCER_ENABLE_VAULT=1`
        is set at startup.
        """
        return recall_vault(query, vault_dir=vault_dir)

def _reset_default_sessions_on_boot() -> None:
    """Clears stale default 'main'/'subagent' counters and session meter when a fresh MCP server starts."""
    for sid in ("main", "subagent"):
        try:
            GLOBAL_STATE_DB.reset_turn_count(sid)
        except Exception as exc:
            logger.warning("Failed to reset default session %s on boot: %s", sid, exc)
    try:
        from tokenbouncer.meter import GLOBAL_METER
        GLOBAL_METER.reset_session()
    except Exception as exc:
        logger.warning("Failed to reset session meter on boot: %s", exc)

if __name__ == "__main__":
    _reset_default_sessions_on_boot()
    try:
        if is_auto_update_enabled():
            from tokenbouncer.updater import start_background_check
            start_background_check()
    except Exception as exc:
        logger.warning("Failed to start opt-in background update check: %s", exc)
    mcp.run()
