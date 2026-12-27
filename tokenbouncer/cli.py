"""
TokenBouncer — Unified CLI Entrypoint (cli.py)
==============================================
Provides command-line commands for TokenBouncer:
- tokenbouncer           : Starts the FastMCP server (default stdio mode)
- tokenbouncer exec      : Safe command executor for hook integration (supports --b64)
- tokenbouncer stats     : Prints live session & lifetime token savings to terminal
- tokenbouncer dash      : Regenerates and opens the visual ROI dashboard
- tokenbouncer review    : Runs the pre-commit diff pruner and bloat audit
- tokenbouncer init      : 1-click installer and IDE hook/MCP config injector
"""

import sys
import os
import base64
import argparse

from tokenbouncer.config import get_logger

logger = get_logger(__name__)

if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

# Local package directory
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))


def _print_opt_in_update_notice() -> None:
    """Display cached update notice only when auto-update is explicitly enabled."""
    try:
        from tokenbouncer.config import is_auto_update_enabled
        if not is_auto_update_enabled():
            return
        from tokenbouncer.updater import read_update_status, update_notice
        notice = update_notice(read_update_status())
        if notice:
            print(notice)
    except Exception as exc:
        logger.warning("Failed to check opt-in update notice: %s", exc)

def main():
    parser = argparse.ArgumentParser(
        prog="tokenbouncer",
        description="🛡️ TokenBouncer — Zero-RAM Autonomous Token Guardrail & MCP Suite",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Available commands")

    # exec subcommand (for Claude Code / agent hook transparent interception)
    exec_parser = subparsers.add_parser("exec", help="Execute a shell command through TokenBouncer's lossless CCR proxy")
    exec_parser.add_argument("--b64", type=str, default=None, help="Base64-encoded command string (prevents shell chaining leaks)")
    exec_parser.add_argument("--timeout", type=int, default=None, help="Command timeout in seconds (default: TOKENBOUNCER_TIMEOUT or 600)")
    exec_parser.add_argument("cmd_args", nargs=argparse.REMAINDER, help="Raw command and arguments (if not using --b64)")

    # stats subcommand
    stats_parser = subparsers.add_parser("stats", help="Print live and lifetime token savings stats to the terminal")
    stats_parser.add_argument("--html", action="store_true", help="Regenerate and open the HTML ROI dashboard on demand")
    stats_parser.add_argument("--no-open", "--no-browser", dest="no_browser", action="store_true", help="With --html, generate dashboard without opening browser")

    # band subcommand (native floating desktop bar)
    band_parser = subparsers.add_parser("band", aliases=["deck"], help="Launch native always-on-top floating desktop status bar")
    band_parser.add_argument("--mini", action="store_true", help="Start minimized as a small floating button")
    band_parser.add_argument("--top", action="store_true", help="Dock to screen top")
    band_parser.add_argument("--web", action="store_true", help="Open as HTML deck in web browser instead of desktop window")

    # dashboard subcommand
    dash_parser = subparsers.add_parser("dashboard", aliases=["dash"], help="Open the Visual Dashboard or Control Deck HUD")
    dash_parser.add_argument("--no-open", "--no-browser", dest="no_browser", action="store_true", help="Generate dashboard without opening browser")
    dash_parser.add_argument("--float", "--top", dest="float_mode", action="store_true", help="Launch native always-on-top desktop floating band")
    dash_parser.add_argument("--mini", action="store_true", help="Start minimized as a small floating button")

    # review subcommand (pre-commit git diff auditor)
    review_parser = subparsers.add_parser("review", help="Audit active git diff for bloat, unnecessary dependencies, and YAGNI")
    review_parser.add_argument("--staged", action="store_true", help="Audit staged changes only")
    review_parser.add_argument("--no-ollama", action="store_true", help="Skip local Ollama analysis")

    # on / off / status session toggle commands
    subparsers.add_parser("on", aliases=["enable"], help="Enable TokenBouncer interception")
    subparsers.add_parser("off", aliases=["disable"], help="Temporarily disable TokenBouncer interception (raw pass-through)")
    subparsers.add_parser("status", help="Show TokenBouncer active/disabled status and HUD metrics")
    subparsers.add_parser("check", aliases=["diag", "doctor"], help="Run automated pre-flight diagnostics")
    reset_parser = subparsers.add_parser("reset", help="Reset turn counters and cached session reads")
    reset_parser.add_argument("session_id", nargs="?", default=None, help="Optional session_id to reset (defaults to all)")

    # update subcommand (consent-gated: never applies anything without explicit confirmation)
    update_parser = subparsers.add_parser("update", help="Review incoming TokenBouncer updates and apply them only after confirmation")
    update_parser.add_argument("--check", action="store_true", help="Only list incoming commits; change nothing")
    update_parser.add_argument("--yes", action="store_true", help="Apply without the interactive prompt (explicit consent)")

    # init subcommand
    init_parser = subparsers.add_parser("init", help="Initialize TokenBouncer in the active workspace or run global install")
    init_parser.add_argument("--global", dest="is_global", action="store_true", help="Run full global installer and IDE configuration across all editors")
    init_parser.add_argument("--shared", action="store_true", help="Write exclusions to .gitignore instead of stealth .git/info/exclude")
    init_parser.add_argument("--dry-run", action="store_true", help="Simulate installation without making file modifications")
    init_parser.add_argument("--vault", type=str, default=None, help="Custom Second Brain / Obsidian vault path")
    init_parser.add_argument("--prompt", action="store_true", help="Force interactive prompt even if vault is detected")

    # install-rules / rules subcommand
    rules_parser = subparsers.add_parser("install-rules", aliases=["rules"], help="Deploy or update TokenBouncer v2.3 universal rules across IDEs and workspaces")
    rules_parser.add_argument("--global", dest="is_global", action="store_true", default=True, help="Update global IDE rule files (~/.gemini/GEMINI.md, Cline, Roo, Claude)")
    rules_parser.add_argument("--workspace", type=str, default=None, help="Target workspace directory to update AGENTS.md (defaults to current dir if AGENTS.md exists)")
    rules_parser.add_argument("--force", action="store_true", default=True, help="Force overwrite/update existing TokenBouncer rules block")
    rules_parser.add_argument("--dry-run", action="store_true", help="Simulate rule installation without making file modifications")

    # uninstall subcommand
    uninstall_parser = subparsers.add_parser("uninstall", help="Remove TokenBouncer Claude Code hooks cleanly")
    uninstall_parser.add_argument("--dry-run", action="store_true", help="Preview hook removal without making file modifications")

    # serve / run subcommand (explicit MCP server start)
    serve_parser = subparsers.add_parser("serve", aliases=["run"], help="Start the TokenBouncer FastMCP server")
    serve_parser.add_argument("--with-vault", action="store_true", help="Enable Obsidian vault tools in MCP schema")

    # If no arguments provided, default directly to running MCP server (for IDE MCP client compatibility)
    if len(sys.argv) == 1:
        from tokenbouncer.server import mcp
        mcp.run()
        return 0

    args, unknown = parser.parse_known_args()

    if args.subcommand == "exec":
        from tokenbouncer.cli_interceptor import run_command_pruned
        cmd_args = list(args.cmd_args or [])
        if cmd_args and cmd_args[0] == "--":
            cmd_args = cmd_args[1:]

        if args.b64:
            try:
                decoded_cmd = base64.b64decode(args.b64).decode("utf-8")
            except Exception as e:
                print(f"❌ [TokenBouncer Error: Failed to decode base64 command: {e}]", file=sys.stderr)
                sys.exit(1)
            out, exit_code = run_command_pruned(decoded_cmd, timeout=args.timeout)
        elif cmd_args:
            out, exit_code = run_command_pruned(cmd_args, timeout=args.timeout)
        elif unknown:
            out, exit_code = run_command_pruned(list(unknown), timeout=args.timeout)
        else:
            print("❌ [TokenBouncer Error: No command provided to exec]", file=sys.stderr)
            sys.exit(1)

        print(out)
        sys.exit(exit_code)

    elif args.subcommand == "stats":
        from tokenbouncer.meter import GLOBAL_METER
        print(GLOBAL_METER.get_summary())
        try:
            from tokenbouncer.state_db import StateDB
            cwd = os.getcwd()
            turn_status = StateDB(cwd=cwd).get_session_turn_status(cwd=cwd)
            status = turn_status.get("cache_status", "COLD")
            turn_count = int(turn_status.get("turn_count", 0))
            est_tokens = int(turn_status.get("est_context_tokens", 0))
            est_k = round(est_tokens / 1000.0, 1)
            idle_seconds = turn_status.get("idle_seconds")
            ttl = int(turn_status.get("cache_ttl_seconds", 300))
            if turn_count > 0 and idle_seconds is not None:
                idle_int = int(idle_seconds)
                if idle_int < 60:
                    idle_str = f"{idle_int}s"
                else:
                    idle_str = f"{idle_int // 60}m {idle_int % 60}s"
                print(
                    f"⏱️ Session Cache Status: {status} | Turns: {turn_count} | "
                    f"Est. Context: ~{est_k}k tokens | Idle: {idle_str} (TTL: {ttl}s)"
                )
            else:
                print(
                    f"⏱️ Session Cache Status: {status} | Turns: {turn_count} | "
                    f"Est. Context: ~0k tokens (TTL: {ttl}s)"
                )
        except Exception as exc:
            logger.warning("Failed to read session cache status for stats: %s", exc)
        _print_opt_in_update_notice()
        if getattr(args, "html", False):
            import webbrowser
            from pathlib import Path
            from tokenbouncer.dashboard import update_dashboard
            path = update_dashboard()
            should_open = not getattr(args, "no_browser", False) and not os.environ.get("CI")
            if should_open:
                try:
                    webbrowser.open(Path(path).as_uri())
                    print(f"📊 Dashboard opened in your browser: {path}")
                except Exception as exc:
                    logger.warning("Failed to open dashboard in browser: %s", exc)
                    print(f"📊 Dashboard generated: {path}")
            else:
                print(f"📊 Dashboard generated: {path}")
        return 0

    elif args.subcommand in ["band", "deck"]:
        if getattr(args, "web", False):
            import webbrowser
            from pathlib import Path
            deck_path = os.path.join(CURRENT_DIR, "deck.html")
            print(f"🎛️ [TokenBouncer Control Deck]\nFile: {deck_path}")
            webbrowser.open(Path(deck_path).as_uri())
            return 0
        try:
            from tokenbouncer.band_window import launch_band
            print("🎛️ [TokenBouncer Desktop Band: Launching always-on-top floating status bar...]")
            rc = launch_band(dock_top=getattr(args, "top", False), start_minimized=getattr(args, "mini", False))
            return rc if isinstance(rc, int) else 0
        except Exception as e:
            print(f"⚠️ [TokenBouncer Band Unavailable]: Tkinter or desktop display unavailable ({e}). Try `tokenbouncer band --web` instead.")
            return 1

    elif args.subcommand in ["dashboard", "dash"]:
        import webbrowser
        from pathlib import Path
        if getattr(args, "float_mode", False) or getattr(args, "mini", False):
            try:
                from tokenbouncer.band_window import launch_band
                print("🎛️ [TokenBouncer Desktop Band: Launching always-on-top floating status bar...]")
                rc = launch_band(dock_top=getattr(args, "float_mode", False), start_minimized=getattr(args, "mini", False))
                return rc if isinstance(rc, int) else 0
            except Exception as e:
                print(f"⚠️ [TokenBouncer Band Unavailable]: Tkinter or desktop display unavailable ({e}).")
                return 1
        from tokenbouncer.dashboard import update_dashboard
        path = update_dashboard()
        should_open = not getattr(args, "no_browser", False) and not os.environ.get("CI")
        if should_open:
            try:
                webbrowser.open(Path(path).as_uri())
                print(f"📊 Dashboard opened in your browser: {path}")
            except Exception as exc:
                logger.warning("Failed to open dashboard in browser: %s", exc)
                print(f"📊 Dashboard generated: {path}")
        else:
            print(f"📊 Dashboard generated: {path}")
        return 0

    elif args.subcommand == "review":
        from tokenbouncer.diff_pruner import review_diff
        report = review_diff(staged_only=args.staged, use_ollama=not args.no_ollama)
        print(report)
        return 0

    elif args.subcommand in ["on", "enable"]:
        from tokenbouncer.meter import set_tokenbouncer_disabled
        set_tokenbouncer_disabled(False)
        print("🛡️ [TokenBouncer ENABLED: Interception and circuit breakers are active]")
        return 0

    elif args.subcommand in ["off", "disable"]:
        from tokenbouncer.meter import set_tokenbouncer_disabled
        set_tokenbouncer_disabled(True)
        print("⏸️ [TokenBouncer DISABLED: All tools operating in raw passthrough mode]")
        return 0

    elif args.subcommand == "status":
        from tokenbouncer.meter import is_tokenbouncer_disabled, GLOBAL_METER
        status_text = "DISABLED (Passthrough)" if is_tokenbouncer_disabled() else "ACTIVE (Guarded)"
        print(f"🛡️ TokenBouncer Status: {status_text}")
        print(GLOBAL_METER.get_summary())
        _print_opt_in_update_notice()
        return 0

    elif args.subcommand in ["check", "diag", "doctor"]:
        from tokenbouncer.diagnostics import run_diagnostics
        res = run_diagnostics(verbose=True)
        return 0 if res["all_passed"] else 1

    elif args.subcommand == "reset":
        from tokenbouncer.state_db import GLOBAL_STATE_DB
        from tokenbouncer.meter import GLOBAL_METER
        if args.session_id:
            GLOBAL_STATE_DB.reset_turn_count(args.session_id)
        else:
            GLOBAL_STATE_DB.reset_all()
            GLOBAL_METER.reset_session()
        scope = args.session_id or "all sessions"
        print(f"🔄 [TokenBouncer Reset: Cleared turn counters for {scope}]")
        return 0

    elif args.subcommand == "update":
        from tokenbouncer.updater import run_update
        sys.exit(run_update(check_only=args.check, assume_yes=args.yes))

    elif args.subcommand == "init":
        from tokenbouncer.install import run_install, init_project
        if getattr(args, "is_global", False):
            return run_install(dry_run=args.dry_run, custom_vault=args.vault, force_prompt=getattr(args, "prompt", False))
        else:
            return init_project(shared=args.shared, dry_run=args.dry_run)

    elif args.subcommand in ["install-rules", "rules"]:
        from tokenbouncer.install import inject_global_rules, init_project
        from pathlib import Path
        print("=" * 70)
        print("🛡️ Deploying TokenBouncer v2.3 Universal Rules")
        print("=" * 70)

        # 1. Global rules injection
        if getattr(args, "is_global", True):
            res = inject_global_rules(dry_run=args.dry_run, force=getattr(args, "force", True))
            print(f"• Global Rules:\n   • {res}")

        # 2. Workspace rules injection
        ws_path = Path(args.workspace).resolve() if args.workspace else Path.cwd().resolve()
        agents_path = ws_path / "AGENTS.md"
        if args.workspace or agents_path.exists():
            init_project(target_dir=ws_path, dry_run=args.dry_run, update_rules=getattr(args, "force", True))

        return 0

    elif args.subcommand == "uninstall":
        from tokenbouncer.install import uninstall_claude_code_hooks
        msg = uninstall_claude_code_hooks(dry_run=args.dry_run)
        print(msg)
        return 1 if isinstance(msg, str) and msg.startswith("⚠️") else 0

    elif args.subcommand in ["serve", "run"]:
        if getattr(args, "with_vault", False):
            os.environ["TOKENBOUNCER_ENABLE_VAULT"] = "1"
        from tokenbouncer.server import mcp
        mcp.run()
        return 0

    else:
        parser.print_help()
        return 0

if __name__ == "__main__":
    sys.exit(main())
