# 🛡️ TokenBouncer Architectural Invariants & Agent Guardrails

AI agents developing or modifying this repository MUST strictly preserve these 6 architectural invariants:

---

## 1. Zero-Leak Namespace Invariant
* All library modules live under `tokenbouncer/` (e.g. `tokenbouncer/server.py`).
* Never add new single-file `.py` modules to the repository root. Root contains only shims or entrypoints.

---

## 2. Strict Claude Code Hook JSON Schema
Claude Code expects the exact nested schema below in `~/.claude/settings.json`. Never output flat `"command"` fields at the matcher level.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python /path/to/hooks/tokenbouncer_pretooluse.py"
          }
        ]
      }
    ],
    "PreCompact": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python /path/to/hooks/tokenbouncer_precompact.py"
          }
        ]
      }
    ]
  }
}
```

---

## 3. Sacred Permission & Security Boundary
* **NEVER emit `"permissionDecision": "allow"`:** PreToolUse hooks MUST NOT auto-approve commands. The user's confirmation gate is inviolable.
* **Transparent Command Wrapping:** Wrap commands transparently via `tokenbouncer exec -- <command>` so the human user and audit logs see the raw command. Never mask commands inside opaque base64.
* **Safe Trivial List:** `TRIVIAL_COMMANDS` must ONLY contain read-only inspection commands (`ls`, `pwd`, `git status`, `git diff`, `git log`). Destructive commands (`rm`, `git checkout`, `del`) MUST NEVER be bypassed.

### Valid PreToolUse Output Payload:
```json
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "updatedInput": {
      "command": "tokenbouncer exec -- <original command>"
    }
  }
}
```

### Valid PreCompact Output Payload:
```json
{
  "hookSpecificOutput": {
    "hookEventName": "PreCompact"
  }
}
```

---

## 4. Zero Cross-Project Contamination
* STRICTLY PROHIBITED: Hardcoding personal project names, private Google Apps Script webhooks, or local machine root paths.
* Vault discovery must only check standard Obsidian registries or default to `~/TokenBouncer-Vault`.

---

## 5. Never Clobber User Settings (Safe Backup Invariant)
* Any installer modifying user JSON files (`~/.claude/settings.json`, `~/.cursor/mcp.json`) MUST create a `.json.bak` copy before writing.
* If a JSON configuration file contains syntax errors or invalid JSON, abort with an error. **NEVER overwrite with empty `{}`.**

---

## 6. Lean 3-Tool MCP Surface
* MCP tools registered to coding agents are strictly 3: `bouncer_run`, `bouncer_scout`, and `bouncer_peek`.
* Human diagnostic tools (`review`, `stats`, `dashboard`) live exclusively in the CLI (`tokenbouncer review`, `tokenbouncer stats`, `tokenbouncer dash`).
