# 🛡️ TokenBouncer v3.2.4

> **Local Context Protection, Loop Guard & Workspace Bouncer for AI Coding Agents**

[![PyPI](https://img.shields.io/pypi/v/tokenbouncer)](https://pypi.org/project/tokenbouncer/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-emerald.svg)](https://python.org)
[![CI](https://github.com/deemwave-dev/TokenBouncer/actions/workflows/ci.yml/badge.svg)](https://github.com/deemwave-dev/TokenBouncer/actions/workflows/ci.yml)

AI coding agents act like hyperactive interns with your credit card—reading thousand-line files top-to-bottom, looping on the exact same error while editing the wrong code until your quota dies, and poking into `.env` files. **TokenBouncer** sits locally at the door as a **zero-LLM, zero-daemon bouncer**: it strips log and file noise before it hits your context window (while keeping sanitized logs saved locally one lookup away), stops untouched retry loops and cross-edit same-error thrash loops early, and blocks `.env`/secret files at the workspace boundary.

![TokenBouncer Dashboard Preview](https://raw.githubusercontent.com/deemwave-dev/TokenBouncer/main/assets/dashboard-preview.png)

TokenBouncer v3.2.4 is built to **cooperate with your editor and agent**, not fight them:

- **Default-first MCP routing without lockouts:** Native editor tools (`Bash`, `Read`, `Grep`) remain available for dev servers, small files, and fallback—TokenBouncer never locks you out.
- **Zero lost logs (even on timeouts):** Full command outputs (including partial stdout/stderr captured on `TimeoutExpired`) are sanitized of plaintext secrets and saved locally under `.tokenbouncer/cache/<hash>.log` (50-file ring buffer) one `#<hash>` lookup away.
- **Strict fail-open reliability:** If local SQLite state or `.tokenbouncer/cache/` is locked or read-only, TokenBouncer falls back cleanly and returns the raw output and exact exit code.
- **Zero bloat by default:** Optional extras (Obsidian vault, local Ollama, desktop floating band, background update notices) stay disabled unless you opt in.

---

## Compatibility Status

| Host Environment | Integration Mechanism | Status |
| :--- | :--- | :--- |
| **Google Antigravity (Windows)** | MCP routing via rules | **Daily Driver / Battle-Tested** |
| **Claude Code CLI** | MCP + Lifecycle Hooks (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PreCompact`, `UserPromptSubmit`) | **MCP Cross-Platform; Lifecycle Hooks target `Bash` (PowerShell hook support on roadmap)** |
| **Cursor / Windsurf (macOS & Linux)** | MCP server + rules | **MCP Implemented & CI-Tested (Community Beta)** |

---

## Quick Start

### 1. Install

For a **permanent install** (recommended for fast startup, `tokenbouncer check`, and Claude Code hooks), install with `uv tool` or `pip`:

```bash
uv tool install tokenbouncer
# or
pip install tokenbouncer

# Or try zero-install per-project init via uvx (writes a stable `uvx --from tokenbouncer tokenbouncer serve` MCP entry)
uvx tokenbouncer init
```

To install the latest commit from source instead, use `pip install git+https://github.com/deemwave-dev/TokenBouncer.git`. If you cloned the repository locally, you can also use the 1-click platform installers (`./install.sh` on Linux/macOS, `install.command` on macOS, or `install.bat` on Windows), or install in editable mode for local development:

```bash
git clone https://github.com/deemwave-dev/TokenBouncer.git
cd TokenBouncer
pip install -e .
```

### 2. Initialize Your Setup

Choose **Option A** (standalone per-project setup) or **Option B** (global cross-IDE setup) — each works cleanly and independently:

#### Option A: Per-Project Local Setup (`tokenbouncer init`)

Standalone per-project MCP setup with **zero global side effects** (never touches `~/.claude/` or other global IDE configs). Configures workspace `.mcp.json`, local `.tokenbouncer/` state, stealth `.git/info/exclude` entries, and project `AGENTS.md` rules (skipped if global rules are already active). `tokenbouncer check` passes cleanly in a project-local workspace without `~/.claude`:

```bash
# Initialize TokenBouncer in the current project workspace
tokenbouncer init

# Preview planned file changes without modifying anything on disk
tokenbouncer init --dry-run

# Write git exclusions to shared .gitignore instead of stealth .git/info/exclude
tokenbouncer init --shared
```

#### Option B: Global Cross-IDE Setup (`tokenbouncer init --global`)

Works from any directory (including `$HOME` or `%TEMP%`). Relocates the runtime to `~/.tokenbouncer/bin`, writes global config to `~/.tokenbouncer/config.json`, configures global IDE MCP manifests (Claude Code, Cursor, Windsurf, Antigravity, Cline/Roo), registers all 5 Claude Code lifecycle hooks in `~/.claude/settings.json`, and installs single-scope global rules:

```bash
tokenbouncer init --global
```

- **Global MCP tools** (`bouncer_run`, `bouncer_scout`, `bouncer_peek`) work immediately across **every** repo with zero per-repo setup (storing state externally under `~/.tokenbouncer/workspaces/<hash>/`).
- **Claude Code `Bash` lifecycle hooks** stay polite by default and activate automatically in any repo you opt in with `tokenbouncer init` (or across all repos if you export `TOKENBOUNCER_ALL_PROJECTS=1`).

### 3. Open Your Live Dashboard

Launch your local visual ROI dashboard anytime from your terminal:

```bash
tokenbouncer dashboard
```

This regenerates `Dashboard.html` from your local stats, opens it automatically in your default browser (pass `--no-open` to generate without opening a browser), and includes a 1-click **📸 Get Shareable Image** button to export a downloadable PNG ROI card.

---

## Core v3.2.4 Architecture & Capabilities

### 1. Lean 3-Tool MCP Surface

TokenBouncer registers only **3 core MCP tools** by default to keep fixed prompt schema overhead small:

| MCP Tool | Purpose |
| :--- | :--- |
| **`bouncer_scout`** | Multi-scale structural code inspection (`scale="map"`, `scale="structural"`, or `symbol="Class.method"`) using Python's native `ast` module and Tree-sitter grammars—with an honest `head_fallback` preview when a native grammar is unavailable—plus deterministic directory and glob discovery. |
| **`bouncer_peek`** | Bounded file inspection supporting single slices (`lines=[start, end]`, up to 120 lines), multi-slice reads (`lines=[[s1, e1], [s2, e2]]`, up to 4 sections / 180 lines total in one call), fast regex/substring `grep` matches (±2 lines of context), strict per-line and total byte caps, and cross-working-directory `#<hash>` log lookups via SQLite. |
| **`bouncer_run`** | Direct `shell=False`, `stdin=DEVNULL` command execution that isolates MCP JSON-RPC `stdin` and preserves exact exit codes and quoted arguments. Applies command-aware output pruning with strict per-line/byte ceilings: preserves `pytest` assertions (`>`, `assert`, `E   `) and core traceback frames on failure, anchored summaries on pass, and partial output logs on timeout (`exit 124`). Configurable timeout via `TOKENBOUNCER_TIMEOUT` or `--timeout` (default: `600s`). |

### 2. Pre-Execution 3-Strike Circuit Breaker & Same-Error Thrash Guard

TokenBouncer tracks normalized command/error signatures and working-tree fingerprints (`git status`, `git diff`, plus **untracked file content hashes**) in a local SQLite database (`.tokenbouncer/state.db`) to stop two distinct failure loops pre-execution:

- **Classic 3-Strike Repeat Breaker:** When a failing command is re-run **without any workspace file edits**, halts pre-execution **before spawning Attempt 3** (after 2 consecutive identical failures on an untouched worktree).
- **Same-Error Thrash Guard:** Tracks tracked and untracked file content fingerprints alongside jitter-stripped error signatures (stripping timestamps, PIDs, memory addresses, durations, and temp paths). Editing code after 2 identical failures **allows Attempt 3 to run** so a genuinely valid fix can execute and clear strikes on pass; if blind edits still produce the **exact same normalized error 3 consecutive times**, TokenBouncer halts pre-execution **before spawning Attempt 4**. The counter resets automatically whenever an edit changes the error signature or passes.

Pre-execution halting protects all execution paths:

- `bouncer_run` (MCP)
- `tokenbouncer exec -- <command>` (CLI)
- Claude Code `PreToolUse` hook

Inspecting the cached failure log (`bouncer_peek(target="#<hash>")`) or running `tokenbouncer reset` clears active strikes once you have diagnosed the root cause.

### 3. Polite Claude Code Lifecycle Hooks

TokenBouncer registers five lightweight hooks in `~/.claude/settings.json` without overriding permission prompts or altering `CLAUDE_AUTOCOMPACT_*` settings (and never registers `SessionStart` hooks):

> **Shell Note:** Claude Code lifecycle hooks currently target Claude Code's `Bash` tool (`matcher: "Bash"`). Native Windows PowerShell hook interception is on the roadmap; on Windows, the 3 MCP tools (`bouncer_run`, `bouncer_scout`, `bouncer_peek`) provide full cross-platform protection today.

- **`PreToolUse`**: Never rewrites your `Bash` commands by default. Enforces both the untouched 3-Strike Repeat Breaker (before Strike 3) and the Same-Error Thrash Guard (before Attempt 4 after 3 consecutive identical errors across edits) via exit code `2` with actionable `stderr` guidance. An opt-in `--wrap-test-runners` flag verifies `tokenbouncer` is on `PATH` and automatically skips any command containing shell operators (`&`, `&&`, `||`, `;`, `|`, `^`, `>`, `<`, `\n`, `$()`, or backticks).
- **`PostToolUse`**: Compresses passing `Bash` outputs exceeding 120 lines or 16 KB via `updatedToolOutput` while caching the secret-sanitized log to `.tokenbouncer/cache/<hash>.log`.
- **`PostToolUseFailure`**: Silently records failure strikes and caches secret-sanitized error logs with zero extra tokens injected into context on initial failures.
- **`PreCompact`**: Writes a compact handoff scratchpad (`.tokenbouncer/session_state.md`) before context compaction.
- **`UserPromptSubmit`**: Runs the Pre-Flight Cache & Thread Guard inside opted-in repos (zero disk writes outside opted-in repos), tracking per-session turns and idle time and injecting a compact cold-cache or marathon-session reminder via nested `hookSpecificOutput` without blocking prompt submission.

#### Pre-Flight Cache & Thread Guard

Long coding threads can silently burn tokens in two ways: resuming a large thread after the prompt cache has expired (cold cache), or stretching a single conversation past dozens of turns (marathon session). TokenBouncer tracks per-session turns, estimated context tokens, and idle time locally in SQLite and emits non-blocking reminders suggesting `/compact` or a fresh thread only when thresholds are crossed:

- **Cross-IDE MCP Piggyback:** Beyond Claude Code's `UserPromptSubmit` hook, the same guard piggybacks onto `bouncer_scout`, `bouncer_peek`, and `bouncer_run` responses across Antigravity, Cursor, Windsurf, and Cline (strictly once per tool call, without double-counting) and works in both opted-in `.tokenbouncer/` repos and external `~/.tokenbouncer/workspaces/<hash>/` state directories.
- **Live Cache Warmth Telemetry:** `tokenbouncer stats` reports the active session's live cache warmth (`WARM` vs. `COLD`), turn count, estimated context size, and idle time against your configured TTL.
- **Configuration (`.tokenbouncer/config.json` or `~/.tokenbouncer/config.json`):**

| Config Key | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `cache_guard_enabled` | `TOKENBOUNCER_CACHE_GUARD_ENABLED` | `true` | Enables or disables pre-flight cold-cache and marathon-session reminders. |
| `cache_ttl_seconds` | — | `300` | Idle duration (seconds) after which a session's prompt cache is considered cold. |
| `cache_cold_min_turns` | — | `15` | Minimum turns before an idle session triggers a cold-cache reminder. |
| `cache_cold_min_tokens` | — | `35000` | Minimum estimated context tokens before an idle session triggers a cold-cache reminder (even on low-turn threads). |
| `marathon_turn_limit` | — | `40` | Turn count at which a marathon-session reminder fires (repeats every 20 turns afterward to avoid spam). |

### 4. Workspace Path Jailing, Secret Hygiene & Security Scope

- **Workspace Guardrail (Not an OS/VM Sandbox):** `bouncer_run` and TokenBouncer's path/argument filters are **cooperative workspace guardrails for context protection and accidental secret/loop prevention—NOT an OS, container, or VM security sandbox**. Approved commands execute as your local OS user (`shell=False`, `stdin=DEVNULL`); always run untrusted or adversarial code inside an isolated container or VM sandbox and keep `bouncer_run` on **per-call approval** in your MCP client/IDE.
- **Path Jailing & Cooperative Command Guardrails:** `bouncer_peek` and `bouncer_scout` are jailed to the resolved workspace root and `.tokenbouncer/cache/`. Directory traversal (`..`), escaping symlinks, and common secret paths (`*.env`, `*.env.*`, `.envrc`, `credentials.json`, `*.pem`, `*.key`, `secrets.yaml`, `secrets.yml`, `.netrc`, `.ssh`, `.aws`, `.git/config`, with `.env.example` allowed) are blocked at the boundary. `bouncer_run` also applies cooperative CLI guardrails rejecting `cmd /c` / `cmd /k`, `git grep --no-index`, `git diff --no-index` targeting denied files, sensitive git pathspec globs (`*.env`, `.env*`, `*secret*`, `*credential*`, `*.pem`, `*.key`, `id_rsa*`), non-git parent traversal (`../` / `..\`), and Windows `.cmd`/`.bat` metacharacters including `!VAR!` delayed expansion.
- **Pre-Cache Secret Sanitization:** High-entropy tokens, HTTP(S) Basic Auth URLs, database & message-broker URIs (`postgresql://`, `postgres://`, `mysql://`, `redis://`, `rediss://`, `mongodb://`, `mongodb+srv://`, `amqp://`, `amqps://`, including special-character and multi-`@` passwords), key-value credentials, and PEM private key blocks are redacted *before* logs are written to `.tokenbouncer/cache/<hash>.log` or SQLite.
- **Strict Fail-Open:** If SQLite is locked or `.tokenbouncer/cache/` is read-only or unwritable, TokenBouncer never crashes your workflow—it falls back cleanly and returns the command output and exact exit code.

### 5. Safe, Non-Destructive Installer & Low-Tax Rules

- **Delimited Rule Blocks (<250 tokens):** Rules from [`tokenbouncer/RULES_TEMPLATE.md`](tokenbouncer/RULES_TEMPLATE.md) are wrapped in `<!-- TOKENBOUNCER:START -->` and `<!-- TOKENBOUNCER:END -->` markers, preserving all custom instructions above and below. Rules set clear default-first MCP routing for noisy commands and large files while leaving native tools available for daemons and small reads.
- **JSON Validation & Conditional Backups:** Existing IDE/hook JSON files are parsed and validated before any write—malformed JSON aborts cleanly with exit code `1` without touching disk. UTC backups (`*.bak.<timestamp>`) are created only when a file's contents actually change.
- **Single-Scope Default:** Rules are installed into a single scope by default to avoid duplicating guidelines across global and workspace instruction files.

### 6. On-Demand Visual Dashboard

Generate a standalone, local `Dashboard.html` whenever you want to review session and lifetime telemetry:

```bash
tokenbouncer dashboard
# or
tokenbouncer stats --html
```

The dashboard surfaces conservative, transparently explained metrics—and is generated strictly on demand (never during MCP tool calls) with zero hidden network requests:

- **Per-File Session Baseline Deduplication:** Repeatedly peeking or scouting slices of the same file within a session credits that file's full-file baseline **at most once** (plus any net file growth), preventing inflated savings when reading multiple small slices of a large file.
- **`Est. Money Saved (@ $3/1M tokens)`:** Reference estimate against a `$3.00 / 1M` uncached input-token rate on deduplicated tokens prevented (actual dollar savings vary by model pricing and prompt-cache hit rates).
- **`Est. Time Saved`:** Conservative heuristic of **`~2s` per `1,000` deduplicated tokens saved** plus **`~60s` (`1m`) per pre-execution circuit-breaker/thrash halt** (calls with `0` net saved tokens add `0s`).
- **`Peak Efficiency`:** Net compression ratio after accounting for actual bytes returned.

### 7. Opt-In Extras (Disabled by Default)

Configure optional features in `~/.tokenbouncer/config.json` or `.tokenbouncer/config.json` (or via environment variables):

| Feature | Config Key | Environment Variable | Default |
| :--- | :--- | :--- | :--- |
| Obsidian ADR / Vault recall | `"obsidian_enabled": true` | `TOKENBOUNCER_OBSIDIAN_ENABLED=1` | Disabled |
| Local Ollama diff expansion | `"ollama_enabled": true` | `TOKENBOUNCER_OLLAMA_ENABLED=1` | Disabled |
| Desktop floating status band | `"band_enabled": true` | `TOKENBOUNCER_BAND_ENABLED=1` | Disabled |
| Background update check notice | `"auto_update": true` | `TOKENBOUNCER_AUTO_UPDATE=1` | Disabled |

Updates are always consent-gated: run `tokenbouncer update` manually to review incoming commits before applying (or run `pip install --upgrade tokenbouncer` for package installs).

---

## Deterministic Trimmer Micro-Benchmark (Synthetic Worst-Case Logs)

> **Scope & Honesty Note:** This micro-benchmark executes **0 LLM calls**. It measures deterministic trimmer compression on synthetic worst-case files and verbose logs compared against raw full dumps, and **does not prove end-to-end token savings against native `Grep`/`tail` workflows** or live multi-turn LLM sessions.

All numbers below come directly from [`benchmarks/results_v3.md`](benchmarks/results_v3.md), generated by running live TokenBouncer v3 functions (`scout_file`, `peek_target`, `run_command_pruned`) against raw full-output baseline equivalents inside an isolated temporary workspace.

### Fixed Session Overhead (Measured Directly)

| Component | Source | Chars | Tokens |
| :--- | :--- | ---: | ---: |
| Rules Prompt | `tokenbouncer/RULES_TEMPLATE.md` | 784 | 196 |
| MCP Tool Schemas (3 core tools) | `mcp.list_tools()` (`bouncer_run`: 236, `bouncer_scout`: 364, `bouncer_peek`: 344) | 3,780 | 945 |
| **Total Fixed Overhead** | **Paid once per session** | **4,564** | **1,141** |

### 5-Scenario Breakdown (Gross Tool Output)

| # | Scenario | TB Calls | Baseline Tokens | TokenBouncer v3 Tokens | Gross Saved | Gross % | Notes |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | Scout & inspect bug in large Python module | 2 | 4,448 | 1,666 | 2,782 | 62.5% | 444 lines -> L1 AST skeleton + 30-line slice |
| 2 | Noisy failing pytest run (40 pass + 1 fail) | 1 | 5,080 | 163 | 4,917 | 96.8% | 321 raw lines -> 12 lines (failure preserved + #hash cache) |
| 3 | Verbose passing build log (350 lines) | 1 | 7,249 | 2,087 | 5,162 | 71.2% | 350 lines -> 105 lines (50 head + 50 tail + #hash) |
| 4 | Multi-slice inspection on 500-line module | 1 | 4,573 | 852 | 3,721 | 81.4% | 500 lines -> 3 slices (72 lines total) in 1 call |
| 5 | 3-strike identical failing command loop | 3 | 11,343 | 589 | 10,754 | 94.8% | Child executions: Baseline=3, TB=2 (Strike 3 blocked pre-exec) |

### Gross vs. Net Summary

| Metric | Tokens | % of Baseline |
| :--- | ---: | ---: |
| Total Baseline (5 scenarios) | 32,693 | 100.0% |
| TokenBouncer v3 Gross (tool outputs only) | 5,357 | 16.4% |
| Fixed Session Overhead (`RULES_TEMPLATE.md` + 3 core MCP schemas) | +1,141 | +3.5% |
| **TokenBouncer v3 Net (incl. fixed overhead)** | **6,498** | **19.9%** |
| **Gross Savings** | **27,336** | **83.6%** |
| **Net Savings** | **26,195** | **80.1%** |

- **Breakeven:** **1 typical TokenBouncer call** (`0.33` exact calls at an average of `3,417.0` tokens saved/call) amortizes the `1,141`-token fixed session overhead.
- **Methodology & Caveats:** Measured against synthetic isolated fixtures inside `tempfile.TemporaryDirectory()`. Token counts use `tiktoken` (`cl100k_base`) when installed and fall back to `chars / 4` rounded when `tiktoken` is not installed (the run above used the `chars / 4` fallback on Python 3.11.9). Real-world savings vary depending on file size, test verbosity, and agent call patterns.
- **Reproduce locally:**

```bash
python benchmarks/run_ab_eval.py
```

Full raw JSON and metadata are published in [`benchmarks/results_v3.md`](benchmarks/results_v3.md).

---

## CLI & Environment Reference

### Everyday CLI Commands

```bash
# Run a command through TokenBouncer pruning, 3-strike & same-error thrash protection
tokenbouncer exec -- pytest tests/

# Override command timeout (seconds; default: TOKENBOUNCER_TIMEOUT or 600)
tokenbouncer exec --timeout 120 -- pytest tests/

# Print session and lifetime token stats (including live cache warmth) in your terminal
tokenbouncer stats

# Generate and open the standalone local HTML dashboard on demand
tokenbouncer dashboard
tokenbouncer stats --html

# Review incoming updates and apply only after confirmation
tokenbouncer update
tokenbouncer update --check

# Temporarily bypass TokenBouncer (100% raw passthrough) or re-enable
tokenbouncer off
tokenbouncer on

# Clear strike/thrash counters and cached session state
tokenbouncer reset

# Audit active git diff (pre-commit review) or check environment health
tokenbouncer review
tokenbouncer check
```

> You can also bypass interception for a single prompt with the `[no-bouncer]` prefix or globally with `TOKENBOUNCER_DISABLE=1`.

### Environment Variables

| Variable | Description | Default |
| :--- | :--- | :--- |
| `TOKENBOUNCER_TIMEOUT` | Default command timeout in seconds for `bouncer_run` / `exec` | `600` |
| `TOKENBOUNCER_DISABLE` | Set to `1` for 100% passthrough mode | `0` |
| `TOKENBOUNCER_CACHE_GUARD_ENABLED` | Enable or disable pre-flight cold-cache and marathon-session reminders (`1` / `0`) | `1` |
| `TOKENBOUNCER_OBSIDIAN_ENABLED` | Enable opt-in Obsidian vault ADR tools (`1` / `true`) | `0` |
| `TOKENBOUNCER_VAULT_DIR` | Custom path to an Obsidian / ADR notes directory | unset |
| `TOKENBOUNCER_OLLAMA_ENABLED` | Enable opt-in local Ollama analysis (`1` / `true`) | `0` |
| `TOKENBOUNCER_BAND_ENABLED` | Enable opt-in desktop floating status band (`1` / `true`) | `0` |
| `TOKENBOUNCER_AUTO_UPDATE` | Enable opt-in cached update notices (`1` / `true`) | `0` |

---

## License

TokenBouncer is open-source software licensed under the [MIT License](LICENSE) and provided "AS IS", without warranty of any kind. See [`SECURITY.md`](SECURITY.md) for the local threat model and vulnerability reporting policy.

**Trademark & Non-Affiliation Disclaimer:** TokenBouncer is an independent, non-commercial open-source project and is not affiliated with, endorsed by, or sponsored by Google, Anthropic, Cursor (Anysphere), Windsurf (Codeium), or Obsidian. All product names, logos, and brands mentioned in this repository are trademarks or registered trademarks of their respective owners.
