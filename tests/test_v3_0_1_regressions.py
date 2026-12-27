"""
TokenBouncer v3.0.1 — Isolated Regression Suite
================================================
Covers all v3.0.1 fixes in fully isolated `tmp_path` workspaces with zero
mutation of the repository or real user home:
1. MCP stats sync from a non-project launcher CWD -> project `.tokenbouncer/stats.json` & `cli stats`.
2. Relative path session-root anchoring with strict security deny-list enforcement.
3. `bouncer_peek` grep-only mode (merged hunks, `--` separators, FastMCP schema, regex safety, 0-match, 120L cap).
4. `bouncer_peek` per-line width truncation across single-slice, multi-slice, and grep-only modes.
5. Auto-populating `.git/info/exclude` (never touching `.gitignore`) upon `.tokenbouncer/` creation.
6. Dedicated React JSX & TSX structural scouting (`structural`, `map`, and `symbol` scales).
7. Sharpened v3.0.1 `RULES_TEMPLATE.md` token budget, wording, and `install.py` fallback parity.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

import tokenbouncer
import tokenbouncer.cli_interceptor as cli_interceptor
import tokenbouncer.install as install_mod
import tokenbouncer.local_scout as local_scout
import tokenbouncer.server as server_mod
import tokenbouncer.state_db as state_db_mod
from tokenbouncer.config import get_external_workspace_dir, reset_session_project_root
from tokenbouncer.server import bouncer_peek, bouncer_run, bouncer_scout, mcp
from tokenbouncer.state_db import StateDB

REPO_ROOT = Path(__file__).resolve().parent.parent


def _clean_subproc_env(home_dir: Path) -> Dict[str, str]:
    """Return an isolated subprocess environment pointing at the local repo package."""
    env = dict(os.environ)
    env.pop("TOKENBOUNCER_DISABLE", None)
    env.pop("TOKENBOUNCER_DIR", None)
    env.pop("TOKENBOUNCER_ROOT", None)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str
    return env


def _extract_mcp_text(result: Any) -> str:
    """Extract text payload from FastMCP call_tool return across FastMCP versions."""
    if isinstance(result, tuple) and result:
        result = result[0]
    if hasattr(result, "content") and isinstance(result.content, list):
        result = result.content
    if isinstance(result, list):
        return "\n".join(getattr(item, "text", str(item)) for item in result)
    return getattr(result, "text", str(result))


def _isolate_state_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StateDB:
    """Bind GLOBAL_STATE_DB to an isolated tmp_path database across all modules."""
    state_dir = tmp_path / "_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    db = StateDB(str(state_dir / "state.db"))
    monkeypatch.setattr(state_db_mod, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(cli_interceptor, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(local_scout, "GLOBAL_STATE_DB", db, raising=False)
    monkeypatch.setattr(server_mod, "GLOBAL_STATE_DB", db, raising=False)
    return db


def _setup_launcher_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Simulate an IDE MCP server running from a non-project launcher directory."""
    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    launcher_dir = fake_home / "AppData" / "Local" / "Programs" / "antigravity"
    launcher_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(launcher_dir)
    reset_session_project_root()
    _isolate_state_db(tmp_path, monkeypatch)
    return fake_home, launcher_dir


def _build_large_python_file(num_funcs: int = 25) -> str:
    """Generate a >110-line Python module with clear functions and docstrings."""
    lines = ['"""Sample service module for regression testing."""', "", "CONST_VERSION = '3.0.1'", ""]
    for idx in range(1, num_funcs + 1):
        lines.extend(
            [
                f"def compute_metric_{idx:02d}(value: int) -> int:",
                f'    """Compute metric number {idx:02d} with deterministic scaling."""',
                f"    baseline = value + {idx}",
                f"    adjusted = baseline * 2 - {idx % 5}",
                "    return adjusted",
                "",
            ]
        )
    return "\n".join(lines) + "\n"


def _build_realistic_jsx_component() -> str:
    """Generate a >110-line realistic React JSX component with imports, hooks, and JSX landmarks."""
    return (
        """import React, {
  useState,
  useEffect,
  useCallback,
} from 'react';
import {
  MapContainer,
  TileLayer,
  Marker,
  Popup,
} from 'react-leaflet';
import { useSpots } from '../context/SpotsContext';
import SpotCard from './SpotCard';

const DEFAULT_ZOOM = 13;
const TILE_URL = 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png';
const TILE_ATTRIBUTION = '&copy; OpenStreetMap contributors';

const LegendOverlay = ({ items, activeCategory, onSelect }) => (
  <aside className="legend-overlay" aria-label="Map legend">
    <h3 className="legend-title">Categories</h3>
    <ul className="legend-list">
      {items.map((item) => (
        <li key={item.id} className={activeCategory === item.id ? 'active' : ''}>
          <button type="button" onClick={() => onSelect(item.id)}>
            <span className="legend-dot" style={{ backgroundColor: item.color }} />
            <span className="legend-label">{item.label}</span>
          </button>
        </li>
      ))}
    </ul>
  </aside>
);

export default function MapView({ center = [48.8566, 2.3522], zoom = DEFAULT_ZOOM }) {
  const { spots, loading, refreshSpots } = useSpots();
  const [selectedId, setSelectedId] = useState(null);
  const [activeCategory, setActiveCategory] = useState('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [viewportCenter, setViewportCenter] = useState(center);

  useEffect(() => {
    setViewportCenter(center);
  }, [center]);

  useEffect(() => {
    if (!spots.length && !loading) {
      refreshSpots();
    }
  }, [spots.length, loading, refreshSpots]);

  const handleSelectSpot = useCallback((spotId) => {
    setSelectedId((prev) => (prev === spotId ? null : spotId));
  }, []);

  const handleSelectCategory = useCallback((categoryId) => {
    setActiveCategory(categoryId);
    setSelectedId(null);
  }, []);

  const filteredSpots = spots.filter((spot) => {
    const matchesCategory = activeCategory === 'all' || spot.category === activeCategory;
    const matchesQuery =
      !searchQuery.trim() ||
      spot.name.toLowerCase().includes(searchQuery.trim().toLowerCase());
    return matchesCategory && matchesQuery;
  });

  const legendItems = [
    { id: 'all', label: 'All Spots', color: '#3b82f6' },
    { id: 'coffee', label: 'Coffee', color: '#a16207' },
    { id: 'park', label: 'Parks', color: '#15803d' },
    { id: 'gallery', label: 'Galleries', color: '#7e22ce' },
  ];

  const selectedSpot = filteredSpots.find((spot) => spot.id === selectedId) || null;

  return (
    <section className="map-view-shell">
      <header className="map-toolbar">
        <input
          type="search"
          value={searchQuery}
          onChange={(event) => setSearchQuery(event.target.value)}
          placeholder="Filter visible spots..."
          aria-label="Filter visible spots"
        />
        <span className="spot-counter">{filteredSpots.length} visible</span>
      </header>

      <div className="map-canvas-wrapper">
        <MapContainer
          center={viewportCenter}
          zoom={zoom}
          scrollWheelZoom
          className="leaflet-map-root"
        >
          <TileLayer url={TILE_URL} attribution={TILE_ATTRIBUTION} />
          {filteredSpots.map((spot) => (
            <Marker
              key={spot.id}
              position={[spot.lat, spot.lng]}
              eventHandlers={{ click: () => handleSelectSpot(spot.id) }}
            >
              <Popup>
                <div className="spot-popup-body">
                  <strong>{spot.name}</strong>
                  <p>{spot.summary}</p>
                  <SpotCard spot={spot} compact />
                </div>
              </Popup>
            </Marker>
          ))}
        </MapContainer>

        <LegendOverlay
          items={legendItems}
          activeCategory={activeCategory}
          onSelect={handleSelectCategory}
        />
      </div>

      {selectedSpot && (
        <footer className="selected-spot-drawer">
          <SpotCard spot={selectedSpot} />
        </footer>
      )}
    </section>
  );
}
"""
    )


def _build_realistic_tsx_component() -> str:
    """Generate a >110-line realistic React TSX component with interface, hooks, and JSX landmarks."""
    return (
        """import React, { useState, useMemo, useCallback } from 'react';
import { MapContainer, TileLayer, Marker, Popup } from 'react-leaflet';
import { useSpots } from '../context/SpotsContext';
import type { SpotItem } from '../types/spots';

export interface MapProps {
  initialCenter: [number, number];
  initialZoom?: number;
  highlightCategory?: string;
  onSpotSelected?: (spot: SpotItem) => void;
}

interface FilterToolbarProps {
  total: number;
  query: string;
  onQueryChange: (value: string) => void;
}

const FilterToolbar: React.FC<FilterToolbarProps> = ({ total, query, onQueryChange }) => {
  return (
    <div className="filter-toolbar">
      <input
        type="text"
        value={query}
        onChange={(event) => onQueryChange(event.target.value)}
        placeholder="Search map spots..."
      />
      <span className="toolbar-total">{total} results</span>
    </div>
  );
};

export const MapPanel: React.FC<MapProps> = ({
  initialCenter,
  initialZoom = 12,
  highlightCategory = 'all',
  onSpotSelected,
}) => {
  const { spots } = useSpots();
  const [query, setQuery] = useState<string>('');
  const [activeId, setActiveId] = useState<string | null>(null);
  const [showSatellite, setShowSatellite] = useState<boolean>(false);

  const visibleSpots = useMemo<SpotItem[]>(() => {
    const normalized = query.trim().toLowerCase();
    return spots.filter((spot: SpotItem) => {
      const categoryMatch =
        highlightCategory === 'all' || spot.category === highlightCategory;
      const textMatch =
        !normalized ||
        spot.name.toLowerCase().includes(normalized) ||
        spot.summary.toLowerCase().includes(normalized);
      return categoryMatch && textMatch;
    });
  }, [spots, query, highlightCategory]);

  const handleMarkerClick = useCallback(
    (spot: SpotItem) => {
      setActiveId(spot.id);
      if (onSpotSelected) {
        onSpotSelected(spot);
      }
    },
    [onSpotSelected]
  );

  const tileUrl = showSatellite
    ? 'https://tiles.example.org/satellite/{z}/{x}/{y}.png'
    : 'https://tiles.example.org/streets/{z}/{x}/{y}.png';

  const activeSpot = useMemo(
    () => visibleSpots.find((item) => item.id === activeId) ?? null,
    [visibleSpots, activeId]
  );

  return (
    <div className="map-panel-root">
      <FilterToolbar
        total={visibleSpots.length}
        query={query}
        onQueryChange={setQuery}
      />

      <div className="map-panel-controls">
        <button
          type="button"
          onClick={() => setShowSatellite((prev) => !prev)}
        >
          {showSatellite ? 'Switch to Streets' : 'Switch to Satellite'}
        </button>
      </div>

      <div className="map-panel-stage">
        <MapContainer
          center={initialCenter}
          zoom={initialZoom}
          className="map-panel-leaflet"
        >
          <TileLayer url={tileUrl} attribution="Example Maps" />
          {visibleSpots.map((spot) => (
            <Marker
              key={spot.id}
              position={[spot.lat, spot.lng]}
              eventHandlers={{ click: () => handleMarkerClick(spot) }}
            >
              <Popup>
                <article className="map-popup-card">
                  <h4>{spot.name}</h4>
                  <p>{spot.summary}</p>
                </article>
              </Popup>
            </Marker>
          ))}
        </MapContainer>
      </div>

      {activeSpot ? (
        <aside className="map-panel-detail">
          <strong>{activeSpot.name}</strong>
          <span>{activeSpot.category}</span>
        </aside>
      ) : null}
    </div>
  );
};
"""
    )


# ---------------------------------------------------------------------------
# 1. MCP stats sync from non-project launcher CWD -> project stats.json & CLI
# ---------------------------------------------------------------------------


def test_mcp_stats_sync_from_non_project_launcher_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP tools launched from IDE install dir sync stats into target project and show up in `cli stats`."""
    fake_home, launcher_dir = _setup_launcher_env(tmp_path, monkeypatch)

    proj = tmp_path / "sample_proj"
    (proj / ".git").mkdir(parents=True)
    target_file = proj / "service.py"
    target_file.write_text(_build_large_python_file(num_funcs=25), encoding="utf-8")

    scout_out = bouncer_scout(str(target_file), session_id="sync_1", subagent=True)
    assert "Access Denied" not in scout_out
    assert "compute_metric_01" in scout_out

    peek_out = bouncer_peek(str(target_file), lines=[1, 10], session_id="sync_2", subagent=True)
    assert "Access Denied" not in peek_out
    assert "CONST_VERSION" in peek_out

    py_exe = Path(sys.executable).as_posix()
    run_out = bouncer_run(
        f'"{py_exe}" -c "print(\'x\'*5000)"',
        cwd=str(proj),
        session_id="sync_3",
        subagent=True,
    )
    assert "Access Denied" not in run_out

    # Non-opted-in repo (.git only) stores stats externally under ~/.tokenbouncer/workspaces/<hash>/
    assert not (proj / ".tokenbouncer").exists(), "Non-opted-in repo must not receive unsolicited .tokenbouncer/"
    stats_file = get_external_workspace_dir(proj) / "stats.json"
    assert stats_file.is_file(), f"Expected external workspace stats.json at {stats_file}"
    stats_data = json.loads(stats_file.read_text(encoding="utf-8"))
    assert int(stats_data.get("calls", 0)) >= 3
    assert int(stats_data.get("lifetime_tokens_saved", 0)) > 0

    assert not (launcher_dir / ".tokenbouncer").exists()

    proc = subprocess.run(
        [sys.executable, "-m", "tokenbouncer.cli", "stats"],
        cwd=str(proj),
        env=_clean_subproc_env(fake_home),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"cli stats failed: {proc.stderr}"
    lifetime_lines = [line for line in proc.stdout.splitlines() if "Lifetime savings:" in line]
    assert lifetime_lines, f"Expected Lifetime savings line in output:\n{proc.stdout}"
    lifetime_line = lifetime_lines[0]
    assert "0 calls" not in lifetime_line, f"Expected non-zero calls in:\n{proc.stdout}"
    assert "~0 tokens prevented" not in lifetime_line, f"Expected non-zero savings in:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# 2. Relative path session-root anchoring & security deny-list enforcement
# ---------------------------------------------------------------------------


def test_relative_path_session_root_and_security_denylist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session project root enables relative paths after anchoring without weakening deny-lists."""
    fake_home, _launcher_dir = _setup_launcher_env(tmp_path, monkeypatch)

    proj = tmp_path / "session_proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    (proj / ".env").write_text("API_KEY=super_secret_value\n", encoding="utf-8")

    jsx_rel = "src/context/SpotsContext.jsx"
    jsx_path = proj / "src" / "context" / "SpotsContext.jsx"
    jsx_path.parent.mkdir(parents=True)
    jsx_path.write_text(
        "\n".join(
            [
                "import React, { createContext, useContext, useState } from 'react';",
                "const SpotsContext = createContext(null);",
                "export function SpotsProvider({ children }) {",
                "  const [spots, setSpots] = useState([]);",
                "  return <SpotsContext.Provider value={{ spots, setSpots }}>{children}</SpotsContext.Provider>;",
                "}",
                "export const useSpots = () => useContext(SpotsContext);",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    stray = fake_home / "outside.txt"
    stray.write_text("OUTSIDE_PROJECT_CONTENT\n", encoding="utf-8")

    # Step A: before any project root is known, relative path is denied with clear hint
    res_a = bouncer_scout(jsx_rel, session_id="sess_a", subagent=True)
    assert "access denied" in res_a.lower()
    assert "cwd" in res_a.lower() or "absolute path" in res_a.lower()

    # Step B: explicit cwd succeeds and establishes session project root
    res_b = bouncer_scout(jsx_rel, cwd=str(proj), session_id="sess_b", subagent=True)
    assert "access denied" not in res_b.lower()
    assert "SpotsProvider" in res_b

    # Step C: remembered session root allows relative scout & peek WITHOUT cwd
    res_c_scout = bouncer_scout(jsx_rel, session_id="sess_c1", subagent=True)
    assert "access denied" not in res_c_scout.lower()
    assert "SpotsProvider" in res_c_scout

    res_c_peek = bouncer_peek(jsx_rel, lines=[1, 5], session_id="sess_c2", subagent=True)
    assert "access denied" not in res_c_peek.lower()
    assert "createContext" in res_c_peek

    # Step D: absolute path also establishes session root after reset
    reset_session_project_root()
    res_d_abs = bouncer_scout(str(jsx_path), session_id="sess_d1", subagent=True)
    assert "access denied" not in res_d_abs.lower()
    assert "SpotsProvider" in res_d_abs

    res_d_rel = bouncer_peek(jsx_rel, lines=[1, 3], session_id="sess_d2", subagent=True)
    assert "access denied" not in res_d_rel.lower()
    assert "SpotsContext" in res_d_rel

    # Step E: security deny-list remains strictly enforced with active session root
    blocked_targets = [
        "~/.ssh/id_rsa",
        "~/.aws/credentials",
        ".env",
        ".git/config",
        "../../etc/passwd",
        "/etc/passwd",
        str(stray),
    ]
    for idx, blocked in enumerate(blocked_targets, start=1):
        res_peek_blocked = bouncer_peek(blocked, session_id=f"sess_e_p{idx}", subagent=True)
        assert "access denied" in res_peek_blocked.lower(), f"Expected peek Access Denied for {blocked!r}: {res_peek_blocked}"
        res_scout_blocked = bouncer_scout(blocked, session_id=f"sess_e_s{idx}", subagent=True)
        assert "access denied" in res_scout_blocked.lower(), f"Expected scout Access Denied for {blocked!r}: {res_scout_blocked}"

    # Escaping symlink inside proj accessed via relative path (without cwd) must still be denied
    escape_link = proj / "escape.txt"
    try:
        os.symlink(stray, escape_link)
    except OSError:
        return

    res_sym_peek = bouncer_peek("escape.txt", session_id="sess_e_sym1", subagent=True)
    assert "access denied" in res_sym_peek.lower()
    res_sym_scout = bouncer_scout("escape.txt", session_id="sess_e_sym2", subagent=True)
    assert "access denied" in res_sym_scout.lower()


# ---------------------------------------------------------------------------
# 3. bouncer_peek grep-only mode & FastMCP schema validation
# ---------------------------------------------------------------------------


def test_bouncer_peek_grep_only_mode_and_fastmcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grep-only peek merges overlapping ±2 hunks, separates disjoint hunks with `--`, handles FastMCP, regex metachars, 0-matches, and 120L cap."""
    _isolate_state_db(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    sample = tmp_path / "grep_sample.js"
    lines = [f"const filler_{i:02d} = {i};" for i in range(1, 61)]
    lines[9] = "const first = 'TARGET_TOKEN_ALPHA';"      # line 10
    lines[11] = "const second = 'TARGET_TOKEN_BETA';"     # line 12
    lines[29] = "useEffect(() => { console.log('init'); }, []);"  # line 30
    lines[44] = "const third = 'TARGET_TOKEN_GAMMA';"     # line 45
    sample.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Direct grep-only peek without lines
    res = bouncer_peek(str(sample), grep="TARGET_TOKEN", session_id="grep_1", subagent=True)
    assert "Access Denied" not in res
    assert "3 matches" in res

    rendered_nums = [
        int(m.group(1))
        for m in (re.match(r"^(\d+):\s", ln) for ln in res.splitlines())
        if m is not None
    ]
    # Overlapping ±2 around lines 10 & 12 merge cleanly into 8..14 without duplicates
    for expected_ln in range(8, 15):
        assert rendered_nums.count(expected_ln) == 1, f"Expected line {expected_ln} exactly once in:\n{res}"
    # Disjoint hunk around line 45 -> 43..47 separated by '--'
    for expected_ln in range(43, 48):
        assert rendered_nums.count(expected_ln) == 1, f"Expected line {expected_ln} exactly once in:\n{res}"
    assert "\n--\n" in res
    assert 25 not in rendered_nums
    assert "filler_25" not in res

    # FastMCP tool call without lines parameter succeeds cleanly
    mcp_raw = asyncio.run(
        mcp.call_tool(
            "bouncer_peek",
            {
                "target": str(sample),
                "grep": "TARGET_TOKEN",
                "session_id": "mcp_g",
                "subagent": True,
            },
        )
    )
    mcp_text = _extract_mcp_text(mcp_raw)
    assert "TARGET_TOKEN_ALPHA" in mcp_text
    assert "TARGET_TOKEN_GAMMA" in mcp_text
    assert "\n--\n" in mcp_text

    # Unbalanced regex metacharacter falls back cleanly to literal search
    res_meta = bouncer_peek(str(sample), grep="useEffect(", session_id="grep_meta", subagent=True)
    assert "30: useEffect(() => {" in res_meta
    assert "Error" not in res_meta

    # Zero matches returns clean 0-match report without error
    res_zero = bouncer_peek(str(sample), grep="NONEXISTENT_XYZ", session_id="grep_zero", subagent=True)
    assert "0 matches" in res_zero
    assert "No matching lines found" in res_zero

    # 300-line file matching every 5th line caps cleanly at <= 120 rendered lines with truncation footer
    big_file = tmp_path / "grep_capped.txt"
    big_lines = [
        f"row {i:03d} MATCH payload" if i % 5 == 0 else f"row {i:03d} normal line"
        for i in range(1, 301)
    ]
    big_file.write_text("\n".join(big_lines) + "\n", encoding="utf-8")

    res_cap = bouncer_peek(str(big_file), grep="MATCH", session_id="grep_cap", subagent=True)
    cap_rendered_nums = [
        int(m.group(1))
        for m in (re.match(r"^(\d+):\s", ln) for ln in res_cap.splitlines())
        if m is not None
    ]
    assert len(cap_rendered_nums) <= 120
    assert len(cap_rendered_nums) == 120
    assert "Showing 120 of" in res_cap


# ---------------------------------------------------------------------------
# 4. bouncer_peek per-line width truncation
# ---------------------------------------------------------------------------


def test_bouncer_peek_line_width_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-slice, multi-slice, and grep-only peeks cap ultra-wide lines with `… [truncated]`."""
    _isolate_state_db(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)

    wide_file = tmp_path / "dense_table.md"
    dense_line = "| DENSE_ROW | " + ("column_data_segment_" * 35) + " |"
    assert len(dense_line) > 650

    wide_file.write_text(
        "\n".join(
            [
                "# Normal Header Line",
                "Normal intro paragraph stays intact.",
                "Normal middle line three.",
                dense_line,
                "Normal closing line five.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res_single = bouncer_peek(str(wide_file), lines=[1, 5], session_id="wide_1", subagent=True)
    res_multi = bouncer_peek(str(wide_file), lines=[[1, 2], [4, 5]], session_id="wide_2", subagent=True)
    res_grep = bouncer_peek(str(wide_file), grep="DENSE_ROW", session_id="wide_3", subagent=True)

    for label, output in (
        ("single-slice", res_single),
        ("multi-slice", res_multi),
        ("grep-only", res_grep),
    ):
        assert "… [truncated]" in output, f"Expected truncation marker in {label}:\n{output}"
        max_len = max(len(line) for line in output.splitlines())
        assert max_len <= 350, f"Rendered line too wide ({max_len} chars) in {label}"
        assert "Normal closing line five." in output, f"Expected normal line intact in {label}"

    assert "# Normal Header Line" in res_single
    assert "Normal intro paragraph stays intact." in res_multi


# ---------------------------------------------------------------------------
# 5. Auto .git/info/exclude on .tokenbouncer/ creation (never touching .gitignore)
# ---------------------------------------------------------------------------


def test_auto_git_info_exclude_on_tokenbouncer_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creating .tokenbouncer/ auto-adds `.tokenbouncer/` once to `.git/info/exclude` without touching `.gitignore`."""
    if shutil.which("git") is None:
        pytest.skip("git executable not available")

    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True)
    monkeypatch.delenv("TOKENBOUNCER_DISABLE", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_DIR", raising=False)
    monkeypatch.delenv("TOKENBOUNCER_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    reset_session_project_root()
    _isolate_state_db(tmp_path, monkeypatch)

    repo = tmp_path / "git_repo"
    repo.mkdir()
    git_env = _clean_subproc_env(fake_home)
    subprocess.run(["git", "init"], cwd=str(repo), env=git_env, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")

    gitignore = repo / ".gitignore"
    gitignore.write_text("node_modules/\n", encoding="utf-8")
    app_py = repo / "app.py"
    app_py.write_text("def greet(name: str) -> str:\n    return f'hello {name}'\n", encoding="utf-8")

    monkeypatch.chdir(repo)

    py_exe = Path(sys.executable).as_posix()
    bouncer_run(f'"{py_exe}" -c "print(\'ok\')"', cwd=str(repo), session_id="git_1", subagent=True)
    bouncer_scout(str(app_py), session_id="git_2", subagent=True)
    bouncer_run(f'"{py_exe}" -c "print(\'ok2\')"', cwd=str(repo), session_id="git_3", subagent=True)

    # Non-opted-in repo (.git only): zero local .tokenbouncer/ writes, external storage used instead
    assert not (repo / ".tokenbouncer").exists()
    assert get_external_workspace_dir(repo).is_dir()

    # Explicit opt-in via init_project creates local .tokenbouncer/ and excludes it once in .git/info/exclude
    assert install_mod.init_project(target_dir=repo, update_rules=False) == 0
    # Second round after opt-in verifies idempotency (no duplicate entries)
    bouncer_run(f'"{py_exe}" -c "print(\'ok3\')"', cwd=str(repo), session_id="git_4", subagent=True)

    assert (repo / ".tokenbouncer").is_dir()

    exclude_file = repo / ".git" / "info" / "exclude"
    assert exclude_file.is_file()
    exclude_lines = [ln.strip() for ln in exclude_file.read_text(encoding="utf-8").splitlines()]
    assert exclude_lines.count(".tokenbouncer/") == 1, f"Expected exactly 1 .tokenbouncer/ entry:\n{exclude_lines}"

    assert gitignore.read_text(encoding="utf-8") == "node_modules/\n"

    status_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert ".tokenbouncer" not in status_proc.stdout, f"Unexpected untracked .tokenbouncer:\n{status_proc.stdout}"


# ---------------------------------------------------------------------------
# 6. React JSX & TSX structural scouting
# ---------------------------------------------------------------------------


def test_jsx_and_tsx_structural_scouting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JSX and TSX components >110 lines produce STRUCTURAL skeletons with imports, components, hooks, and JSX landmarks."""
    _isolate_state_db(tmp_path, monkeypatch)

    proj = tmp_path / "react_app"
    (proj / ".git").mkdir(parents=True)
    src_dir = proj / "src" / "components"
    src_dir.mkdir(parents=True)

    jsx_file = src_dir / "MapView.jsx"
    jsx_content = _build_realistic_jsx_component()
    assert len(jsx_content.splitlines()) > 110
    jsx_file.write_text(jsx_content, encoding="utf-8")

    # Level 1: Structural skeleton for JSX
    res_jsx_struct = bouncer_scout(
        str(jsx_file),
        scale="structural",
        cwd=str(proj),
        session_id="jsx_1",
        subagent=True,
    )
    assert "head_fallback" not in res_jsx_struct
    assert "STRUCTURAL" in res_jsx_struct
    for expected in (
        "react",
        "react-leaflet",
        "../context/SpotsContext",
        "MapView",
        "LegendOverlay",
        "useState",
        "useEffect",
        "useCallback",
        "useSpots",
        "<MapContainer>",
        "<TileLayer",
        "[L",
    ):
        assert expected in res_jsx_struct, f"Missing {expected!r} in JSX structural output:\n{res_jsx_struct}"

    # Level 0: Map scale for JSX
    res_jsx_map = bouncer_scout(
        str(jsx_file),
        scale="map",
        cwd=str(proj),
        session_id="jsx_2",
        subagent=True,
    )
    assert "head_fallback" not in res_jsx_map
    assert "MAP" in res_jsx_map
    assert "MapView" in res_jsx_map
    assert "react-leaflet" in res_jsx_map
    assert "useState" in res_jsx_map
    assert "<MapContainer>" in res_jsx_map

    # Level 2: Symbol slice for MapView
    res_jsx_sym = bouncer_scout(
        str(jsx_file),
        symbol="MapView",
        cwd=str(proj),
        session_id="jsx_3",
        subagent=True,
    )
    assert "Access Denied" not in res_jsx_sym
    assert "export default function MapView" in res_jsx_sym
    assert "<MapContainer" in res_jsx_sym

    # Level 1: Structural skeleton for TSX
    tsx_file = src_dir / "MapPanel.tsx"
    tsx_content = _build_realistic_tsx_component()
    assert len(tsx_content.splitlines()) > 110
    tsx_file.write_text(tsx_content, encoding="utf-8")

    res_tsx_struct = bouncer_scout(
        str(tsx_file),
        scale="structural",
        cwd=str(proj),
        session_id="tsx_1",
        subagent=True,
    )
    assert "head_fallback" not in res_tsx_struct
    assert "STRUCTURAL" in res_tsx_struct
    for expected in (
        "MapProps",
        "MapPanel",
        "useState",
        "useMemo",
        "<MapContainer>",
        "<TileLayer",
        "[L",
    ):
        assert expected in res_tsx_struct, f"Missing {expected!r} in TSX structural output:\n{res_tsx_struct}"


# ---------------------------------------------------------------------------
# 7. Sharpened v3.0.1 RULES_TEMPLATE.md & install.py fallback parity
# ---------------------------------------------------------------------------


def test_rules_template_v3_0_1_sharpened_and_under_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RULES_TEMPLATE.md stays <250 tokens, sharpens tool scoping, and matches install.py fallback."""
    template_path = Path(tokenbouncer.__file__).resolve().parent / "RULES_TEMPLATE.md"
    text = template_path.read_text(encoding="utf-8")
    lower = text.lower()

    assert len(text) / 4 < 250, f"Char-estimated tokens too high: {len(text) / 4:.1f}"
    assert len(text.split()) * 1.33 < 250, f"Word-estimated tokens too high: {len(text.split()) * 1.33:.1f}"

    # Zero coercive bans
    assert "STRICTLY PROHIBITED" not in text
    for banned in ("strictly", "prohibited", "forbidden", "required", "must"):
        assert banned not in lower
    assert "native bash" not in lower
    assert "native read" not in lower

    # Finite noisy commands & daemon/watcher guidance
    assert "pytest" in lower
    assert "eslint" in lower
    assert "vite build" in lower
    assert "vite preview" in lower or "dev servers" in lower
    assert "standard terminal" in lower

    # Large-file scoping with cwd/absolute paths & direct-read escape hatch
    assert "bouncer_scout" in text
    assert "bouncer_peek" in text
    assert "150 lines" in text
    assert "cwd" in lower
    assert "absolute paths" in lower
    assert "direct file reads" in lower
    assert "css/security audits" in lower or ("css" in lower and "security" in lower)

    # install.py fallback matches RULES_TEMPLATE.md verbatim
    missing_template = tmp_path / "nonexistent_RULES_TEMPLATE.md"
    monkeypatch.setattr(install_mod, "RULES_TEMPLATE_PATH", missing_template)
    fallback_text = install_mod.get_rules_content()
    assert fallback_text.strip() == text.strip()
