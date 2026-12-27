# 🛡️ TokenBouncer v3 Guidelines

Prefer `bouncer_*` first to cut context noise and failure loops:

- **`bouncer_run(command, cwd)`**: Prefer first for finite test, build, lint, typecheck, and CLI search (`pytest`, `eslint`, `tsc`, `vite build`, `npm test`, `git diff`). Logs cache to `#<hash>`; repeat/thrash failures pause before Strike 3 (inspect `#<hash>` or `tokenbouncer reset`). Use the standard terminal for dev servers (`vite preview`).
- **`bouncer_scout(path, scale="structural", cwd=...)`**: Prefer first (with `cwd` or absolute paths) for directories or files over ~150 lines (or unknown size).
- **`bouncer_peek(target, lines=[s, e] | grep="...", cwd=...)`**: Read slices, `grep` matches, or `#<hash>` logs. Native editor tools and direct file reads remain available for small files (~150 lines), targeted edits, CSS/security audits, or when preferred.
- **User bypass:** Prefix `[no-bouncer]` or run `tokenbouncer off`.
