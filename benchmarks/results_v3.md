# TokenBouncer v3 — Deterministic Trimmer Micro-Benchmark (Synthetic Worst-Case Logs)

Generated automatically by [`benchmarks/run_ab_eval.py`](run_ab_eval.py) against live TokenBouncer v3
functions (`scout_file`, `peek_target`, `run_command_pruned`) in an isolated temporary workspace.

> **Scope & Caveat:** This micro-benchmark executes **0 LLM calls** and compares TokenBouncer's deterministic trimmers against raw full-file/full-log synthetic worst-case payloads. It **does not prove end-to-end token savings against native `Grep`/`tail` workflows** or real multi-turn agent sessions.

## Methodology & Environment

- **Generated (UTC):** `2026-11-27T11:22:11Z`
- **Runtime:** Python `3.11.9` on `Windows 10`
- **Token Counting Method:** `chars / 4 rounded (fallback; tiktoken not installed)`
- **LLM Calls Executed:** `0` (deterministic local trimmer micro-benchmark only).
- **Isolation:** Executed inside `tempfile.TemporaryDirectory()` with `TOKENBOUNCER_DIR` and `TOKENBOUNCER_ROOT` pointed inside the temp directory (zero repo or `~/.tokenbouncer/` side effects).
- **Honest Accounting:** Fixed per-session prompt overhead (`RULES_TEMPLATE.md` + compact JSON schemas for the 3 core MCP tools from `mcp.list_tools()`) is measured directly and deducted from gross tool-output savings to compute **Net Savings**.

## Fixed Session Overhead (Measured Directly)

| Component | Source | Chars | Tokens |
| --- | --- | ---: | ---: |
| Rules Prompt | `tokenbouncer/RULES_TEMPLATE.md` | 784 | 196 |
| MCP Tool Schemas (3 core tools) | `mcp.list_tools()` (`bouncer_run`: 236, `bouncer_scout`: 364, `bouncer_peek`: 344) | 3,780 | 945 |
| **Total Fixed Overhead** | **Paid once per session** | **4,564** | **1,141** |

## Per-Scenario Results (Gross Tool Output)

| # | Scenario | TB Calls | Baseline Tokens | TokenBouncer v3 Tokens | Gross Saved | Gross % | Notes |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | Scout & inspect bug in large Python module | 2 | 4,448 | 1,666 | 2,782 | 62.5% | 444 lines -> L1 AST skeleton + 30-line slice |
| 2 | Noisy failing pytest run (40 pass + 1 fail) | 1 | 5,080 | 163 | 4,917 | 96.8% | 321 raw lines -> 12 lines (failure preserved + #hash cache) |
| 3 | Verbose passing build log (350 lines) | 1 | 7,249 | 2,087 | 5,162 | 71.2% | 350 lines -> 105 lines (50 head + 50 tail + #hash) |
| 4 | Multi-slice inspection on 500-line module | 1 | 4,573 | 852 | 3,721 | 81.4% | 500 lines -> 3 slices (72 lines total) in 1 call |
| 5 | 3-strike identical failing command loop | 3 | 11,343 | 589 | 10,754 | 94.8% | Child executions: Baseline=3, TB=2 (Strike 3 blocked pre-exec) |

## Aggregate 5-Scenario Session Summary (Gross vs. Net)

| Metric | Tokens | % of Baseline |
| --- | ---: | ---: |
| Total Baseline Tokens (raw reads + raw command output) | 32,693 | 100.0% |
| Total TokenBouncer v3 Tool Output Tokens (Gross) | 5,357 | 16.4% |
| Fixed Session Overhead (`RULES_TEMPLATE.md` + 3 MCP Schemas) | +1,141 | +3.5% |
| **Total TokenBouncer v3 Tokens incl. Fixed Overhead (Net)** | **6,498** | **19.9%** |
| **Gross Savings (excluding fixed overhead)** | **27,336** | **83.6%** |
| **Net Savings (after deducting fixed overhead)** | **26,195** | **80.1%** |

### Amortization & Breakeven

- **Average Gross Savings per TokenBouncer Tool Call:** `3,417.0` tokens/call across `8` calls.
- **Average Gross Savings per Scenario:** `5,467.2` tokens/scenario across `5` scenarios.
- **Breakeven Point:** `1` typical TokenBouncer tool calls (`0.33` exact calls, or `0.21` scenarios) fully amortize the `1,141`-token fixed session overhead.

## Embedded JSON Summary

```json
{
  "metadata": {
    "generated_at_utc": "2026-11-27T11:22:11Z",
    "python_version": "3.11.9",
    "platform": "Windows 10",
    "tokenizer_method": "chars / 4 rounded (fallback; tiktoken not installed)",
    "isolated_workspace": true
  },
  "fixed_overhead": {
    "rules_path": "tokenbouncer/RULES_TEMPLATE.md",
    "rules_chars": 784,
    "rules_tokens": 196,
    "schema_tools": [
      "bouncer_run",
      "bouncer_scout",
      "bouncer_peek"
    ],
    "schema_chars": 3780,
    "schema_tokens": 945,
    "per_tool_schema_tokens": {
      "bouncer_run": 236,
      "bouncer_scout": 364,
      "bouncer_peek": 344
    },
    "fixed_overhead_tokens": 1141
  },
  "scenarios": [
    {
      "id": 1,
      "name": "Scout & inspect bug in large Python module",
      "description": "Locate and inspect buggy `calculate_net_invoice_total` (lines 324-353) in a 444-line module: raw read vs `bouncer_scout(structural)` + `bouncer_peek`.",
      "baseline_chars": 17790,
      "baseline_tokens": 4448,
      "tb_tool_calls": 2,
      "tb_chars": 6663,
      "tb_tokens": 1666,
      "gross_tokens_saved": 2782,
      "gross_pct_saved": 62.5,
      "notes": "444 lines -> L1 AST skeleton + 30-line slice"
    },
    {
      "id": 2,
      "name": "Noisy failing pytest run (40 pass + 1 fail)",
      "description": "Verbose `pytest -vv -s` with 40 passing tests + setup/teardown logs and 1 real assertion failure (321 raw lines -> 12 pruned lines).",
      "baseline_chars": 20320,
      "baseline_tokens": 5080,
      "tb_tool_calls": 1,
      "tb_chars": 652,
      "tb_tokens": 163,
      "gross_tokens_saved": 4917,
      "gross_pct_saved": 96.8,
      "notes": "321 raw lines -> 12 lines (failure preserved + #hash cache)"
    },
    {
      "id": 3,
      "name": "Verbose passing build log (350 lines)",
      "description": "Passing build emitting 350 lines of compile/bundle/verify logs: raw stdout vs head(50)+tail(50) truncation + `#hash` pointer.",
      "baseline_chars": 28997,
      "baseline_tokens": 7249,
      "tb_tool_calls": 1,
      "tb_chars": 8347,
      "tb_tokens": 2087,
      "gross_tokens_saved": 5162,
      "gross_pct_saved": 71.2,
      "notes": "350 lines -> 105 lines (50 head + 50 tail + #hash)"
    },
    {
      "id": 4,
      "name": "Multi-slice inspection on 500-line module",
      "description": "Inspect imports (1-20), middle helper (220-245), and bottom handler (440-465) in a 500-line file via a single multi-slice `bouncer_peek`.",
      "baseline_chars": 18291,
      "baseline_tokens": 4573,
      "tb_tool_calls": 1,
      "tb_chars": 3410,
      "tb_tokens": 852,
      "gross_tokens_saved": 3721,
      "gross_pct_saved": 81.4,
      "notes": "500 lines -> 3 slices (72 lines total) in 1 call"
    },
    {
      "id": 5,
      "name": "3-strike identical failing command loop",
      "description": "Agent retries the same failing ~180-line command 3 times: Baseline runs child process 3x (~540 lines) vs TokenBouncer v3 pruning Strikes 1-2 and blocking Strike 3 pre-execution (child runs 2x).",
      "baseline_chars": 45375,
      "baseline_tokens": 11343,
      "tb_tool_calls": 3,
      "tb_chars": 2360,
      "tb_tokens": 589,
      "gross_tokens_saved": 10754,
      "gross_pct_saved": 94.8,
      "notes": "Child executions: Baseline=3, TB=2 (Strike 3 blocked pre-exec)"
    }
  ],
  "aggregate": {
    "scenario_count": 5,
    "total_tb_tool_calls": 8,
    "total_baseline_tokens": 32693,
    "total_tb_gross_tokens": 5357,
    "fixed_overhead_tokens": 1141,
    "total_tb_net_tokens": 6498,
    "gross_saved_tokens": 27336,
    "gross_saved_pct": 83.6,
    "net_saved_tokens": 26195,
    "net_saved_pct": 80.1,
    "avg_gross_saved_per_tb_call": 3417.0,
    "avg_gross_saved_per_scenario": 5467.2,
    "breakeven_tb_calls_exact": 0.33,
    "breakeven_tb_calls_ceil": 1,
    "breakeven_scenarios_exact": 0.21
  }
}
```
