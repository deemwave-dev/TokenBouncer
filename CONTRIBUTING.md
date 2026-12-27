# 🤝 Contributing to TokenBouncer

Thank you for your interest in contributing to **TokenBouncer**! 

TokenBouncer is a zero-RAM, zero-daemon local Model Context Protocol (MCP) proxy and prompt-caching guardrail designed to protect context windows and save API dollars for developers using AI coding agents (Claude Code, Cursor, Windsurf, Antigravity, Cline, Roo Code).

We are an open-source, community-driven project and welcome contributions ranging from 5-minute CLI tool filters to IDE integrations and documentation improvements.

---

## 🏛️ The "Lazy Senior" Rule (Engineering Invariants)

Before writing any code, every contributor must understand TokenBouncer's core design philosophy:

1. **Zero-RAM Invariant:** TokenBouncer never runs resident background daemons. Tools execute on-demand via FastMCP stdio pipes.
2. **Standard Library First:** Always prefer built-in modules (`pathlib`, `json`, `csv`, `ast`, `hashlib`, `shutil`, `re`, `subprocess`) before considering external libraries.
3. **Zero-New-Dependency Invariant:** Strictly **no new third-party dependencies** may be added to `pyproject.toml` without an approved RFC or prior maintainer consent.
4. **Smallest Viable Diff:** Generate the minimum code required to satisfy the requirement while maintaining robust error handling and UTF-8 encoding stability across Windows, macOS, and Linux.
5. **3-Tier Prompt Cache Contract:** Output returns must be deterministic. Never inject dynamic timestamps or mutating receipts into historical conversation turns (Tier 1 & Tier 2 must remain 100% byte-locked).

---

## 🟢 Good First Issues: Add a CLI Tool Cleaner in 5 Minutes!

The easiest and most impactful way to contribute is adding support for noisy terminal tools (e.g. `cargo test`, `vitest`, `go test`, `mvn test`, `docker build`).

When an agent runs a test suite, tools often spew 2,000 lines of passing tests, burning 50,000+ tokens. A TokenBouncer cleaner extracts **only** the failing assertions and summary, saving the user 90% of their tokens.

### How to add a new cleaner:

1. Open [`cli_interceptor.py`](tokenbouncer/cli_interceptor.py).
2. Look for the `clean_tool_output(command, stdout, stderr)` router.
3. Add a focused parser function for your tool:

```python
def _prune_my_tool_output(output: str) -> str:
    """Extracts only failing assertions and summary line."""
    lines = output.splitlines()
    failures = [l for l in lines if "FAIL" in l or "ERROR" in l]
    summary = lines[-1] if lines else ""
    return "\n".join(failures[:15] + [summary])
```

4. Add a unit test in [`tests/`](tests/) with a sample raw stdout fixture.
5. Verify tests pass:
   ```bash
   python -m unittest discover -s tests
   ```

---

## 🛠️ Local Development Setup

1. **Clone the repository:**
   ```bash
   git clone https://github.com/deemwave-dev/TokenBouncer.git
   cd TokenBouncer
   ```

2. **Create a virtual environment:**
   ```bash
   python -m venv .venv
   # On Windows:
   .venv\Scripts\activate
   # On macOS/Linux:
   source .venv/bin/activate
   ```

3. **Install in editable mode:**
   ```bash
   pip install -e .
   ```

4. **Run the test suite:**
   ```bash
   python -m unittest discover -s tests
   python -m unittest test_diff_pruner.py
   ```

5. **Run the Diff Pruner (Self-Audit):**
   Before committing your changes, run TokenBouncer's built-in sanity auditor:
   ```bash
   python diff_pruner.py
   ```
   This verifies you haven't accidentally introduced new dependencies or code bloat.

---

## 💡 What We Need Help With (Roadmap Wishlist)

- **New Command Parsers:** `cargo clippy`, `pytest-cov`, `playwright test`, `dotnet test`, `golangci-lint`.
- **Agent Configuration Automations:** One-click scripts or hooks for Cursor (`.cursor/mcp.json`), Windsurf, Cline, and Zed.
- **Obsidian Dataview Templates:** Visual dashboards and Canvas graphs for exploring auto-generated ADR notes.
- **Documentation & Walkthroughs:** Adding real-world agent case studies and before/after token cost comparisons.

---

## 📋 Pull Request Checklist

When submitting a PR:
- [ ] Code strictly adheres to the "Lazy Senior" Rule (no unnecessary dependencies or over-engineering).
- [ ] All unit tests pass cleanly (`python -m unittest discover -s tests`).
- [ ] Cross-platform safe: Enforces UTF-8 encoding with `errors="replace"` on file and pipe I/O.
- [ ] PR description includes a brief explanation and sample before/after token reduction output.

Thank you for helping developers stop burning their API quotas! 🛡️
