# 🛡️ TokenBouncer Contract (v3.2.4 — Universal Default-First Routing)

AI coding agents operating in this workspace across host editors (Antigravity, Claude Code, Cursor, Windsurf, Cline) can use these collaborative **Default-First** guidelines to keep context lean and avoid failure loops:

1. **Default-First Command Execution (`bouncer_run`):**
   - Prefer `bouncer_run(command, cwd)` first for finite test, build, lint, typecheck, and CLI search commands (`pytest`, `ruff`, `eslint`, `tsc`, `npm test`, `cargo test`, `go test`, `git diff`, etc.).
   - Full untruncated output is cached locally to `.tokenbouncer/cache/<hash>.log` (50-file ring buffer) while noisy log output is pruned before entering context.
   - Pre-execution loop protection halts untouched command repeats before Attempt 3 via the **3-Strike Circuit Breaker**, and halts blind cross-edit loops before Attempt 4 after 3 consecutive identical normalized errors via the **Same-Error Thrash Guard** (tracking tracked + untracked file content fingerprints while allowing a genuinely new edit to run on Attempt 3).
   - When a strike or thrash pause triggers, inspect `#<hash>` via `bouncer_peek(target="#<hash>", lines=40)` (or run `tokenbouncer reset`) to diagnose the root cause and clear strikes before retrying.
   - Native terminal tools remain available for long-running dev servers, watchers, or interactive REPLs (`vite preview`, dev servers), shell pipelines, or whenever preferred.

2. **Default-First Code & Directory Inspection (`bouncer_scout` & `bouncer_peek`):**
   - Prefer `bouncer_scout(path, scale="structural", symbol=None, cwd=...)` (`map` L0 overview, `structural` L1 AST skeleton with `[L#-#]` tags, `symbol` L2 surgical slice) and `bouncer_peek(target, lines=[s, e] | [[s1, e1], ...] | grep="...", cwd=...)` (single slice up to 120 lines, up to 4 multi-slices / 180 lines total, or `grep` matches with ±2 lines of context) first when exploring directories, searching with `grep`, or reading files over **~150 lines**.
   - If a file's length is unknown, consider scouting or peeking first rather than loading the full raw file into context.
   - Native editor file-reading and editing tools remain available for small files (~150 lines or fewer), targeted edits once line coordinates are known, broad audits, or whenever preferred.

3. **Lean 3-Tool Surface & Passthrough:**
   - Core MCP surface consists of 3 tools: `bouncer_run`, `bouncer_scout`, and `bouncer_peek`.
   - Bypass interception for a single turn by prefixing a prompt with `[no-bouncer]`, toggle session passthrough with `tokenbouncer off` / `tokenbouncer on`, or set `TOKENBOUNCER_DISABLE=1`.

4. **Cache Warmth, Thread Hygiene & Scoped Delegation:**
   - Follow Pre-Flight Cache & Thread Guard reminders when helpful: run `/compact` or start a fresh chat when a large thread goes cold after idle expiry, exceeds marathon turn length, or completes a feature sprint (recording compact handoff state in `.tokenbouncer/session_state.md` when continuing across phases).
   - On hosts supporting subagents, pre-map `File:StartLine-EndLine` coordinates via `bouncer_scout` before delegating multi-file edits (or split work into 2–3 file vertical slices).
   - Prefer single-level delegation (max depth = 1), route build/test verification subagents to fast low-cost models (`flash` / `haiku`), and yield after launching async background tasks rather than polling status in loops.

5. **Surgical Engineering & Diff Audit:**
   - Keep bugfixes bounded: preserve existing `try/except` error handling and caller signatures unless asked otherwise, and prefer standard-library solutions over unrequested third-party packages.
   - Run `tokenbouncer review` before committing to catch diff sprawl, accidentally stripped error handling, or unintended bloat.
