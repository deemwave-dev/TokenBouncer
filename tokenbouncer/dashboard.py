"""
TokenBouncer — Visual ROI Dashboard & Context Telemetry UI (dashboard.py)
=============================================================================================
Generates a standalone, zero-RAM, single-file HTML dashboard in the project root
visualizing token savings, ROI dollars, quota hours, recent interceptions,
discovered Second Brain ADRs, and the native Web Speech briefing.

Features:
- Highly-polished 16-bit retro arcade animated bouncer game loop matching image_11.png:
  * 3 Sprite States: IDLE (breathing, bobbing, foot-tap), BOUNCE/REJECT (athletic lean, open palm thrust), PASS/COME IN (unhooking rope, welcoming gesture).
  * Impact VFX: Vertical deflection laser, shockwaves, 30+ shattered red particles, "BOUNCED!"/"REJECTED!" comic starbursts.
  * Access VFX: Green sparkle trails, confetti, "+TOKEN SAVED!" and "+100" floating arcade score pops.
  * Environment: Elaborate VIP Club portal with flashing marquee bulbs, glowing neon sign, card keypad, and moving silhouette dancing crowd.
  * Retro Atmosphere: CRT scanlines, 1UP / HIGH SCORE HUD, starry sky matrix.
- "🎫 Get VIP Entry Pass" glowing arcade START button.
- 1000x500 Pixel-Art VIP Entry Pass generator (exact 1:1 replica of image_7.png).
- Retro Modal preview with PNG download, dual PNG Blob + companion text clipboard copier, and arcade toast animation.
"""

import os
import re
import json
import sys
import base64
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional
from tokenbouncer.meter import (
    sanitize_log_text,
    _global_stats_dir,
    calculate_est_time_saved_seconds,
    format_time_saved,
)
from tokenbouncer.config import (
    get_logger,
    get_tokenbouncer_dir,
    get_project_root,
    is_obsidian_enabled,
    get_vault_path,
    load_config,
)

logger = get_logger(__name__)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

def _get_banner_assets():
    pkg_dir = Path(__file__).resolve().parent
    banner_dirs = [
        pkg_dir / "assets" / "Banner",
        pkg_dir.parent / "assets" / "Banner",
        get_project_root() / "assets" / "Banner",
    ]
    def _b64(filename: str, mime: str) -> str:
        try:
            from importlib import resources as importlib_resources
            resource = importlib_resources.files("tokenbouncer").joinpath("assets", "Banner", filename)
            if resource.is_file():
                return f"data:{mime};base64,{base64.b64encode(resource.read_bytes()).decode('ascii')}"
        except Exception as exc:
            logger.debug("importlib.resources banner lookup fallback for %s: %s", filename, exc)
        for banner_dir in banner_dirs:
            p = banner_dir / filename
            if p.exists():
                try:
                    with open(p, "rb") as f:
                        return f"data:{mime};base64,{base64.b64encode(f.read()).decode('ascii')}"
                except Exception as exc:
                    logger.warning("Failed to read dashboard banner asset %s: %s", p, exc)
                    return ""
        return ""

    bg = _b64("BG.jpg", "image/jpeg")
    club = _b64("club_BG.gif", "image/gif")
    rest = _b64("bounser_rest.gif", "image/gif")
    stop = _b64("bauncer_stop.gif", "image/gif")
    go = _b64("Bounser_go.gif", "image/gif")
    return bg, club, rest, stop, go

def _scan_adrs(vault_dir: Path) -> List[Dict[str, Any]]:
    """Discovers and parses ADR files from vault_dir."""
    adrs = []
    if not vault_dir.exists():
        return adrs

    search_dirs = [vault_dir / "Agent-ADR", vault_dir / "decisions", vault_dir]
    seen_files = set()

    for s_dir in search_dirs:
        if not s_dir.exists():
            continue
        for root, dirs, files in os.walk(s_dir):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != ".trash"]
            for f in files:
                if not f.endswith(".md"):
                    continue
                fpath = Path(root) / f
                if fpath in seen_files:
                    continue
                seen_files.add(fpath)

                try:
                    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read()

                    has_adr_markers = (
                        "tags: [" in content.lower()
                        or "audio brief" in content.lower()
                        or "### decision" in content.lower()
                        or "## decision" in content.lower()
                        or any(f.lower().startswith(p) for p in ["adr_", "bug_", "handoff_", "spec_"])
                        or "adr" in f.lower()
                    )
                    if not has_adr_markers:
                        continue

                    title_match = re.search(r'(?:title|about):\s*"(.*?)"', content)
                    if not title_match:
                        title_match = re.search(r'(?:title|about):\s*(.+)$', content, re.MULTILINE)
                    if not title_match:
                        title_match = re.search(r'^#+\s+(.+)$', content, re.MULTILINE)
                    title = title_match.group(1).strip() if title_match else f.replace(".md", "")

                    date_match = re.search(r'date:\s*([0-9\-]+)', content)
                    if not date_match:
                        date_match = re.search(r'([0-9]{4}-[0-9]{2}-[0-9]{2})', f)
                    date_str = date_match.group(1) if date_match else datetime.fromtimestamp(fpath.stat().st_mtime).strftime("%Y-%m-%d")

                    project_match = re.search(r'project:\s*"(.*?)"', content)
                    project = project_match.group(1).strip() if project_match else "General"

                    audio_match = re.search(r'#{1,3}\s*(?:🔊\s*)?Audio Brief\s*\n(.*?)(?=\n#{1,3}|\Z)', content, re.DOTALL | re.IGNORECASE)
                    section_match = re.search(r'#{1,3}\s*(?:Decision|The Fix|Immediate Next Step|Purpose|Completed This Session)\s*\n(.*?)(?=\n#{1,3}|\Z)', content, re.DOTALL | re.IGNORECASE)

                    audio_brief = audio_match.group(1).strip() if audio_match else ""
                    if audio_match:
                        snippet = audio_brief[:240]
                    elif section_match:
                        snippet = section_match.group(1).strip()[:240]
                    else:
                        snippet = content[:180].strip()

                    adrs.append({
                        "filename": f,
                        "path": str(fpath),
                        "title": title,
                        "date": date_str,
                        "project": project,
                        "snippet": snippet,
                        "audio_brief": audio_brief,
                        "mtime": fpath.stat().st_mtime
                    })
                except Exception as exc:
                    logger.warning("Failed to parse ADR file %s: %s", fpath, exc)
                    continue

    adrs.sort(key=lambda x: (x.get("date", ""), x.get("mtime", 0)), reverse=True)

    if not adrs and vault_dir.exists():
        try:
            agent_adr_dir = vault_dir / "Agent-ADR"
            agent_adr_dir.mkdir(parents=True, exist_ok=True)
            baseline_file = agent_adr_dir / "ADR_001_TokenBouncer_Architecture_Baseline.md"
            if not baseline_file.exists():
                today_str = datetime.now().strftime("%Y-%m-%d")
                baseline_content = (
                    "---\n"
                    "title: \"TokenBouncer Architecture Baseline\"\n"
                    f"date: {today_str}\n"
                    "project: \"TokenBouncer\"\n"
                    "type: adr\n"
                    "status: accepted\n"
                    "tags: [adr, tokenbouncer, architecture]\n"
                    "---\n\n"
                    "# ADR: TokenBouncer Architecture Baseline\n\n"
                    "## 🔊 Audio Brief\n"
                    "TokenBouncer establishes deterministic context protection and local Second Brain synchronization. "
                    "This baseline architecture activates automated token metering, subagent delegation guardrails, "
                    "and executive audio briefings across development workflows.\n\n"
                    "## Context & Problem\n"
                    "Modern AI coding agents frequently exhaust model context windows through unconstrained command outputs, "
                    "redundant file reads, and deep tool loops. A zero-cold-start architecture is required to meter consumption, "
                    "protect privacy, and index key engineering decisions.\n\n"
                    "## Decision\n"
                    "We enforce a strict 3-tier KV caching layout, local SQLite/JSON metering, and automatic ADR indexing "
                    "into the developer's Second Brain vault. All command execution and structural inspection flow through "
                    "TokenBouncer guardrails with automated fallbacks.\n\n"
                    "## Consequences & Trade-offs\n"
                    "Agent workflows remain bounded under predictable token limits with persistent decision history. "
                    "Initial setup requires workspace vault linking, which auto-seeds baseline architecture records on startup.\n\n"
                    "## Related Nodes\n"
                    "- [[ADR_001_TokenBouncer_Architecture_Baseline]]\n"
                    "- [[Dashboard]]\n"
                )
                baseline_file.write_text(baseline_content, encoding="utf-8")

            if baseline_file.exists():
                audio_brief = (
                    "TokenBouncer establishes deterministic context protection and local Second Brain synchronization. "
                    "This baseline architecture activates automated token metering, subagent delegation guardrails, "
                    "and executive audio briefings across development workflows."
                )
                adrs.append({
                    "filename": baseline_file.name,
                    "path": str(baseline_file),
                    "title": "TokenBouncer Architecture Baseline",
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "project": "TokenBouncer",
                    "snippet": audio_brief[:240],
                    "audio_brief": audio_brief,
                    "mtime": baseline_file.stat().st_mtime
                })
        except Exception as exc:
            logger.warning("Failed to load baseline ADR %s: %s", baseline_file, exc)

    return adrs

def _generate_spoken_briefing(adrs: List[Dict[str, Any]]) -> str:
    """Creates a 3-sentence spoken-style executive briefing of latest decisions."""
    if not adrs:
        return (
            "Welcome to TokenBouncer. Your context guardrails and Second Brain vault are active. "
            "As you build and hit architectural milestones, executive audio summaries of your decisions will be generated here."
        )

    top_3 = adrs[:3]
    d1 = top_3[0]
    p1 = d1.get("project", "Core Architecture")
    t1 = d1.get("title", "system update")

    d1_audio = d1.get("audio_brief", "").strip()
    if d1_audio:
        s1 = d1_audio
    else:
        s1 = f"In the latest architectural update for {p1}, the team established {t1}."
    
    if len(top_3) > 1:
        d2 = top_3[1]
        t2 = d2.get("title", "additional invariants")
        d2_audio = d2.get("audio_brief", "").strip()
        if d2_audio:
            s2 = d2_audio
        else:
            s2 = f"This builds on earlier milestones including {t2}, reinforcing local privacy and zero-overhead execution."
    else:
        s2 = "This decision solidifies codebase invariants and protects runtime predictability across agent workflows."

    s3 = "All corresponding architectural invariants are verified and indexed."

    return f"{s1} {s2} {s3}"

DASHBOARD_CSS = r"""
:root {
  --bg: #090d16;
  --card-bg: #111827;
  --card-border: #1f2937;
  --text: #f3f4f6;
  --text-muted: #9ca3af;
  --emerald: #10b981;
  --emerald-bg: rgba(16, 185, 129, 0.1);
  --purple: #8b5cf6;
  --purple-bg: rgba(139, 92, 246, 0.12);
  --blue: #3b82f6;
  --blue-bg: rgba(59, 130, 246, 0.1);
  --amber: #f59e0b;
  --amber-bg: rgba(245, 158, 11, 0.1);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  background-color: var(--bg);
  color: var(--text);
  line-height: 1.5;
  padding: 2rem 1.5rem;
}
.container {
  max-width: 1200px;
  margin: 0 auto;
}
header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 1.5rem;
  padding-bottom: 1.25rem;
  border-bottom: 1px solid var(--card-border);
  flex-wrap: wrap;
  gap: 1rem;
}
.brand {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}
.brand-icon {
  font-size: 2rem;
}
.brand-title {
  font-size: 1.5rem;
  font-weight: 700;
  letter-spacing: -0.025em;
}
.brand-subtitle {
  font-size: 0.85rem;
  color: var(--text-muted);
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 1rem;
  flex-wrap: wrap;
}
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  padding: 0.45rem 0.95rem;
  border-radius: 9999px;
  font-size: 0.825rem;
  font-weight: 600;
  background: var(--purple-bg);
  color: #c4b5fd;
  border: 1px solid rgba(139, 92, 246, 0.35);
}
.pulse-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background-color: #10b981;
  box-shadow: 0 0 8px #10b981;
  animation: pulse 2s infinite;
}
@keyframes pulse {
  0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }
  70% { transform: scale(1); box-shadow: 0 0 0 6px rgba(16, 185, 129, 0); }
  100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
}

/* Retro Arcade START Button (Get VIP Entry Pass) */
.btn-arcade-start {
  background: linear-gradient(180deg, #f59e0b 0%, #d97706 100%);
  color: #0b0f19;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.72rem;
  padding: 0.65rem 1.25rem;
  border: 2px solid #fef08a;
  border-radius: 6px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 0.6rem;
  box-shadow: 0 0 15px rgba(245, 158, 11, 0.6), inset 0 2px 0 rgba(255, 255, 255, 0.5), inset 0 -2px 0 rgba(0, 0, 0, 0.3);
  animation: arcadePulse 1.8s infinite ease-in-out;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  transition: all 0.15s ease;
}
.btn-arcade-start:hover {
  transform: translateY(-2px) scale(1.03);
  box-shadow: 0 0 25px rgba(245, 158, 11, 0.9), inset 0 2px 0 rgba(255, 255, 255, 0.7);
}
.btn-arcade-start:active {
  transform: translateY(2px) scale(0.98);
  box-shadow: 0 0 8px rgba(245, 158, 11, 0.4);
}
@keyframes arcadePulse {
  0%, 100% {
    box-shadow: 0 0 12px rgba(245, 158, 11, 0.5), inset 0 2px 0 rgba(255, 255, 255, 0.4);
    border-color: #fef08a;
  }
  50% {
    box-shadow: 0 0 24px rgba(245, 158, 11, 0.85), inset 0 2px 0 rgba(255, 255, 255, 0.7);
    border-color: #ffffff;
  }
}
.arcade-blink-pill {
  background: #000000;
  color: #fbbf24;
  font-size: 0.6rem;
  padding: 0.15rem 0.4rem;
  border-radius: 3px;
  border: 1px solid #fbbf24;
  animation: arcadeBlink 1s infinite steps(1);
}
@keyframes arcadeBlink {
  0%, 49% { opacity: 1; }
  50%, 100% { opacity: 0.3; }
}

/* Glowing Neon Header GitHub Star Button */
.btn-arcade-star {
  background: linear-gradient(180deg, #1f293d 0%, #111827 100%);
  color: #fef08a;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.65rem;
  padding: 0.65rem 1.15rem;
  border: 2px solid #eab308;
  border-radius: 6px;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  box-shadow: 0 0 15px rgba(234, 179, 8, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.2);
  animation: starGlow 2.5s infinite ease-in-out;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  transition: all 0.15s ease;
  white-space: nowrap;
}

/* Glowing Neon Header Community Feedback Button */
.btn-arcade-feedback {
  background: linear-gradient(180deg, #1e1b4b 0%, #0f172a 100%);
  color: #38bdf8;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.65rem;
  padding: 0.65rem 1.15rem;
  border: 2px solid #0284c7;
  border-radius: 6px;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  box-shadow: 0 0 15px rgba(2, 132, 199, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.2);
  transition: all 0.15s ease;
  letter-spacing: 0.04em;
  white-space: nowrap;
}
.btn-arcade-feedback:hover {
  border-color: #38bdf8;
  color: #ffffff;
  box-shadow: 0 0 25px rgba(56, 189, 248, 0.8), inset 0 1px 0 rgba(255, 255, 255, 0.5);
  transform: translateY(-2px) scale(1.02);
}

/* Beta Waitlist Form in VIP Modal */
.beta-signup-card {
  background: rgba(15, 23, 42, 0.85);
  border: 2px solid #06b6d4;
  border-radius: 8px;
  padding: 1rem;
  margin-bottom: 1rem;
  box-shadow: 0 0 15px rgba(6, 182, 212, 0.25);
}
.beta-signup-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.72rem;
  color: #67e8f9;
  margin-bottom: 0.75rem;
  letter-spacing: 0.05em;
  text-align: center;
}
.beta-signup-inputs {
  display: flex;
  gap: 0.6rem;
  flex-wrap: wrap;
}
.beta-input, .beta-select {
  flex: 1;
  min-width: 170px;
  background: #020617;
  border: 1px solid #334155;
  border-radius: 4px;
  color: #f8fafc;
  padding: 0.5rem 0.75rem;
  font-size: 0.8rem;
  font-family: inherit;
  outline: none;
}
.beta-input:focus, .beta-select:focus {
  border-color: #06b6d4;
  box-shadow: 0 0 8px rgba(6, 182, 212, 0.5);
}
.btn-arcade-claim {
  background: linear-gradient(180deg, #10b981 0%, #059669 100%);
  color: #ffffff;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.65rem;
  padding: 0.55rem 1rem;
  border: 1px solid #34d399;
  border-radius: 4px;
  cursor: pointer;
  box-shadow: 0 0 12px rgba(16, 185, 129, 0.4);
  transition: all 0.15s ease;
  white-space: nowrap;
}
.btn-arcade-claim:hover {
  transform: scale(1.02);
  box-shadow: 0 0 18px rgba(16, 185, 129, 0.8);
}
.beta-confirm-toast {
  margin-top: 0.6rem;
  padding: 0.5rem;
  background: rgba(16, 185, 129, 0.15);
  border: 1px solid #10b981;
  border-radius: 4px;
  color: #34d399;
  font-size: 0.75rem;
  text-align: center;
}

.btn-arcade-star:hover {
  transform: translateY(-2px) scale(1.02);
  background: linear-gradient(180deg, #374151 0%, #1f2937 100%);
  color: #ffffff;
  border-color: #facc15;
  box-shadow: 0 0 25px rgba(234, 179, 8, 0.75), inset 0 2px 0 rgba(255, 255, 255, 0.4);
}
@keyframes starGlow {
  0%, 100% {
    box-shadow: 0 0 12px rgba(234, 179, 8, 0.35);
    border-color: #eab308;
  }
  50% {
    box-shadow: 0 0 22px rgba(234, 179, 8, 0.75);
    border-color: #fef08a;
  }
}

/* Retro CRT Stage Card with Responsive Anchored Layers */
.bouncer-stage-card {
  position: relative;
  width: 100%;
  aspect-ratio: 1280 / 360;
  max-height: 360px;
  background: #05070f;
  border: 3px solid #1f293d;
  box-shadow: 0 0 35px rgba(0, 0, 0, 0.9), inset 0 0 25px rgba(0, 0, 0, 0.9);
  border-radius: 0.75rem;
  overflow: hidden;
  margin-bottom: 2rem;
}
.banner-bg-img {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: left bottom;
  z-index: 1;
  display: block;
}
.banner-club-door {
  position: absolute;
  bottom: 0;
  right: 0;
  height: 100%;
  width: auto;
  aspect-ratio: 365 / 360;
  object-fit: contain;
  object-position: right bottom;
  z-index: 2;
  display: block;
}
.banner-bouncer-sprite {
  position: absolute;
  bottom: 0px;
  right: 18%;
  height: 75%;
  width: auto;
  aspect-ratio: 300 / 280;
  object-fit: contain;
  object-position: center bottom;
  z-index: 3;
  display: block;
  image-rendering: pixelated;
  image-rendering: crisp-edges;
  filter: drop-shadow(0 0 10px rgba(0, 0, 0, 0.7));
  pointer-events: none;
}
#bouncerCanvas {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  z-index: 4;
  pointer-events: none;
  display: block;
}
.bouncer-stage-card::after {
  content: " ";
  display: block;
  position: absolute;
  top: 0; left: 0; bottom: 0; right: 0;
  background: linear-gradient(rgba(18, 16, 16, 0) 50%, rgba(0, 0, 0, 0.28) 50%), linear-gradient(90deg, rgba(255, 0, 0, 0.03), rgba(0, 255, 0, 0.01), rgba(0, 0, 255, 0.03));
  z-index: 3;
  background-size: 100% 3px, 6px 100%;
  pointer-events: none;
  opacity: 0.7;
}

/* 3-Tier Architecture Health Banner */
.frozen-prefix-banner {
  background: linear-gradient(135deg, rgba(17, 24, 39, 0.95) 0%, rgba(15, 23, 42, 0.95) 100%);
  border: 1px solid rgba(59, 130, 246, 0.35);
  border-radius: 0.75rem;
  padding: 1rem 1.5rem;
  margin-bottom: 2rem;
  box-shadow: 0 4px 20px rgba(0, 0, 0, 0.4);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  flex-wrap: wrap;
}
.prefix-tier {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
  flex: 1;
  min-width: 220px;
}
.tier-pill {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.58rem;
  padding: 0.25rem 0.6rem;
  border-radius: 4px;
  width: fit-content;
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
}
.tier-locked {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
  border: 1px solid rgba(16, 185, 129, 0.4);
}
.tier-stable {
  background: rgba(6, 182, 212, 0.15);
  color: #22d3ee;
  border: 1px solid rgba(6, 182, 212, 0.4);
}
.tier-dynamic {
  background: rgba(168, 85, 247, 0.15);
  color: #c084fc;
  border: 1px solid rgba(168, 85, 247, 0.4);
}
.tier-desc {
  font-size: 0.75rem;
  color: #94a3b8;
}
.prefix-arrow {
  color: #64748b;
  font-size: 1.25rem;
  font-weight: 700;
}

/* KPI Cards */
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 1.25rem;
  margin-bottom: 2rem;
}
@media (max-width: 1024px) {
  .kpi-grid {
    grid-template-columns: repeat(2, 1fr);
  }
}
@media (max-width: 640px) {
  .kpi-grid {
    grid-template-columns: 1fr;
  }
}
.kpi-card {
  background: var(--card-bg);
  border: 1px solid var(--card-border);
  border-radius: 0.75rem;
  padding: 1.5rem;
  position: relative;
  overflow: hidden;
  transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
}
.kpi-card:hover {
  transform: translateY(-3px);
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.4);
  border-color: rgba(255, 255, 255, 0.2);
}
.kpi-card::before {
  content: "";
  position: absolute;
  top: 0; left: 0; right: 0; height: 3px;
}
.kpi-card.kpi-emerald::before { background: var(--emerald); }
.kpi-card.kpi-blue::before { background: var(--blue); }
.kpi-card.kpi-amber::before { background: var(--amber); }
.kpi-card.kpi-purple::before { background: var(--purple); }
.kpi-card.kpi-cyan::before { background: #06b6d4; }
.kpi-card.kpi-violet::before { background: #a855f7; }

.kpi-label {
  font-size: 0.825rem;
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  margin-bottom: 0.5rem;
}
.kpi-value {
  font-size: 2rem;
  font-weight: 800;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  letter-spacing: -0.03em;
}
.kpi-subtext {
  font-size: 0.8rem;
  color: var(--text-muted);
  margin-top: 0.35rem;
}

/* Section Cards */
.section-title {
  font-size: 1.15rem;
  font-weight: 700;
  margin-bottom: 1rem;
  display: flex;
  align-items: center;
  gap: 0.5rem;
}
.panel {
  background: var(--card-bg);
  border: 1px solid var(--card-border);
  border-radius: 0.75rem;
  margin-bottom: 2rem;
  overflow: hidden;
}

/* Table */
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.875rem;
}
th {
  background: rgba(255, 255, 255, 0.02);
  text-align: left;
  padding: 0.85rem 1.25rem;
  color: var(--text-muted);
  font-weight: 600;
  border-bottom: 1px solid var(--card-border);
}
td {
  padding: 0.85rem 1.25rem;
  border-bottom: 1px solid rgba(255, 255, 255, 0.03);
}
tr:last-child td { border-bottom: none; }
.code-target {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  max-width: 480px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.text-right { text-align: right; }
.text-center { text-align: center; }
.text-muted { color: var(--text-muted); }
.text-emerald { color: var(--emerald); }
.font-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
.token-savings-neon {
  color: #00ff88;
  font-weight: 700;
  text-shadow: 0 0 10px rgba(0, 255, 136, 0.45);
}
.badge {
  display: inline-block;
  padding: 0.2rem 0.65rem;
  border-radius: 9999px;
  font-size: 0.72rem;
  font-weight: 700;
  letter-spacing: 0.02em;
}
.badge-red {
  background: rgba(239, 68, 68, 0.16);
  color: #f87171;
  border: 1px solid rgba(239, 68, 68, 0.4);
}
.badge-green {
  background: rgba(16, 185, 129, 0.16);
  color: #34d399;
  border: 1px solid rgba(16, 185, 129, 0.4);
}
.badge-blue {
  background: rgba(59, 130, 246, 0.16);
  color: #60a5fa;
  border: 1px solid rgba(59, 130, 246, 0.4);
}
.badge-purple {
  background: rgba(139, 92, 246, 0.16);
  color: #c084fc;
  border: 1px solid rgba(139, 92, 246, 0.4);
}
.tool-sublabel {
  font-size: 0.75rem;
  color: var(--text-muted);
  margin-left: 0.35rem;
}
.hidden-log-row {
  display: none;
}
.table-toggle-bar {
  text-align: center;
  padding: 0.75rem;
  border-top: 1px solid var(--card-border);
  background: rgba(255, 255, 255, 0.015);
}
.btn-toggle-logs {
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid var(--card-border);
  color: var(--text-muted);
  padding: 0.45rem 1.25rem;
  border-radius: 0.375rem;
  font-size: 0.825rem;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s ease;
}
.btn-toggle-logs:hover {
  background: rgba(255, 255, 255, 0.08);
  color: var(--text);
  border-color: #4b5563;
}

/* ADR Grid */
.adr-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 1.25rem;
  padding: 1.25rem;
}
.adr-card {
  background: rgba(255, 255, 255, 0.02);
  border: 1px solid var(--card-border);
  border-radius: 0.5rem;
  padding: 1.15rem;
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
  transition: transform 0.2s ease, border-color 0.2s ease;
}
.adr-card:hover {
  transform: translateY(-2px);
  border-color: rgba(139, 92, 246, 0.5);
}
.adr-meta {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 0.6rem;
}
.adr-title {
  font-size: 0.95rem;
  font-weight: 700;
  margin-bottom: 0.35rem;
  color: #f3f4f6;
  line-height: 1.35;
  overflow-wrap: break-word;
  word-break: break-word;
}
.adr-file-tag {
  font-size: 0.72rem;
  color: #a78bfa;
  margin-bottom: 0.6rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  display: block;
  background: rgba(139, 92, 246, 0.08);
  padding: 2px 6px;
  border-radius: 4px;
  border: 1px solid rgba(139, 92, 246, 0.2);
  width: fit-content;
  max-width: 100%;
}
.adr-snippet {
  font-size: 0.8rem;
  color: var(--text-muted);
  line-height: 1.45;
  overflow-wrap: break-word;
  word-break: break-word;
}

/* TokenBouncer Hero */
.hero-card {
  background: linear-gradient(135deg, rgba(139, 92, 246, 0.15) 0%, rgba(59, 130, 246, 0.12) 100%);
  border: 1px solid rgba(139, 92, 246, 0.35);
  border-radius: 1rem;
  padding: 2.25rem;
  position: relative;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.4);
  margin-top: 1rem;
}
.hero-content {
  width: 100%;
}
.hero-tag {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  background: var(--purple-bg);
  color: #c4b5fd;
  border: 1px solid rgba(139, 92, 246, 0.4);
  padding: 0.3rem 0.75rem;
  border-radius: 9999px;
  font-size: 0.8rem;
  font-weight: 600;
  margin-bottom: 1rem;
}
.hero-title {
  font-size: 1.65rem;
  font-weight: 800;
  letter-spacing: -0.025em;
  margin-bottom: 0.75rem;
  color: #ffffff;
}
.hero-text {
  font-size: 1.05rem;
  color: #d1d5db;
  margin-bottom: 1.5rem;
  line-height: 1.6;
}
.hero-actions {
  display: flex;
  align-items: center;
  gap: 1rem;
  flex-wrap: wrap;
}
.btn-primary {
  background: linear-gradient(135deg, #8b5cf6 0%, #6366f1 100%);
  color: #ffffff;
  border: none;
  padding: 0.85rem 1.75rem;
  border-radius: 0.5rem;
  font-size: 0.95rem;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 0.6rem;
  transition: all 0.2s ease;
  box-shadow: 0 4px 14px rgba(139, 92, 246, 0.35);
}
.btn-primary:hover {
  transform: translateY(-1px);
  box-shadow: 0 6px 20px rgba(139, 92, 246, 0.5);
}
.btn-primary:active {
  transform: translateY(1px);
}
.kpi-pulse {
  animation: kpiGlow 0.8s ease-out;
}
@keyframes kpiGlow {
  0% { transform: scale(1); filter: brightness(1); }
  50% { transform: scale(1.05); filter: brightness(1.5) drop-shadow(0 0 14px rgba(52, 211, 153, 0.9)); }
  100% { transform: scale(1); filter: brightness(1); }
}
.status-pill-sync {
  background: rgba(16, 185, 129, 0.15) !important;
  border: 1px solid rgba(52, 211, 153, 0.4) !important;
  color: #34d399 !important;
}

.speaking-indicator {
  display: none;
  align-items: center;
  gap: 0.5rem;
  color: #a78bfa;
  font-size: 0.85rem;
  font-weight: 600;
}
.speech-box {
  margin-top: 1.25rem;
  padding: 1rem 1.25rem;
  background: rgba(0, 0, 0, 0.3);
  border-left: 3px solid #8b5cf6;
  border-radius: 0.35rem;
  font-size: 0.9rem;
  color: #e5e7eb;
  font-style: italic;
}

/* TokenBouncer 3 Desktop Features Grid */
.desktop-features-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 1rem;
  width: 100%;
  margin: 1.5rem 0;
}
@media (max-width: 820px) {
  .desktop-features-grid {
    grid-template-columns: 1fr;
  }
}
.desktop-feature-item {
  display: flex;
  align-items: flex-start;
  gap: 0.85rem;
  background: rgba(10, 15, 30, 0.55);
  border: 1px solid rgba(139, 92, 246, 0.25);
  border-radius: 0.65rem;
  padding: 1rem 1.15rem;
  backdrop-filter: blur(8px);
  transition: transform 0.2s ease, border-color 0.2s ease;
}
.desktop-feature-item:hover {
  transform: translateY(-2px);
  border-color: rgba(245, 158, 11, 0.5);
}
.feature-icon {
  font-size: 1.5rem;
  line-height: 1;
  flex-shrink: 0;
  margin-top: 0.15rem;
}
.feature-heading {
  font-size: 0.95rem;
  font-weight: 700;
  color: #fbbf24;
  margin-bottom: 0.25rem;
}
.feature-desc {
  font-size: 0.82rem;
  color: #cbd5e1;
  line-height: 1.4;
}

/* Glowing Beta Claim Button */
.btn-beta-claim {
  background: linear-gradient(135deg, #f59e0b 0%, #ec4899 50%, #8b5cf6 100%);
  color: #000000;
  font-weight: 800;
  font-size: 0.98rem;
  padding: 0.85rem 1.75rem;
  border-radius: 0.5rem;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 0.65rem;
  box-shadow: 0 0 25px rgba(245, 158, 11, 0.45);
  transition: all 0.25s ease;
  border: 1px solid rgba(255, 255, 255, 0.3);
  cursor: pointer;
  font-family: inherit;
}
.btn-beta-claim:hover {
  transform: translateY(-2px) scale(1.02);
  box-shadow: 0 0 35px rgba(236, 72, 153, 0.7);
  color: #000000;
}
.beta-spots-pill {
  background: rgba(0, 0, 0, 0.85);
  color: #fbbf24;
  font-size: 0.72rem;
  font-weight: 800;
  padding: 0.2rem 0.5rem;
  border-radius: 9999px;
  letter-spacing: 0.04em;
  border: 1px solid rgba(251, 191, 36, 0.5);
}
.btn-sparkle {
  font-size: 1.15rem;
  animation: pulseSparkle 1.5s infinite;
}
@keyframes pulseSparkle {
  0%, 100% { transform: scale(1); filter: brightness(1); }
  50% { transform: scale(1.25); filter: brightness(1.5); }
}

/* Desktop Beta Clean Form Modal (Screenshot 3) */
.desktop-beta-backdrop {
  display: none;
  position: fixed;
  top: 0; left: 0; width: 100vw; height: 100vh;
  background: rgba(3, 5, 12, 0.88);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  z-index: 100000;
  align-items: center;
  justify-content: center;
  padding: 1.5rem;
  overflow-y: auto;
}
.desktop-beta-backdrop.open {
  display: flex;
  animation: modalFadeIn 0.2s ease-out;
}
.desktop-beta-card {
  position: relative;
  background: rgba(14, 20, 38, 0.98);
  border: 1px solid rgba(139, 92, 246, 0.4);
  border-radius: 1.25rem;
  max-width: 580px;
  width: 100%;
  padding: 2.25rem;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.7), 0 0 40px rgba(139, 92, 246, 0.2);
  color: #f3f4f6;
  text-align: left;
}
.desktop-beta-close {
  position: absolute;
  top: 1.25rem;
  right: 1.25rem;
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid rgba(255, 255, 255, 0.15);
  color: #94a3b8;
  font-size: 1.1rem;
  width: 32px;
  height: 32px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.2s ease;
}
.desktop-beta-close:hover {
  background: rgba(239, 68, 68, 0.2);
  border-color: #ef4444;
  color: #ffffff;
}
.desktop-beta-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  background: #f59e0b;
  color: #000;
  font-weight: 800;
  font-size: 0.75rem;
  padding: 0.25rem 0.65rem;
  border-radius: 9999px;
  margin-bottom: 0.85rem;
  letter-spacing: 0.05em;
}
.desktop-beta-title {
  font-size: 1.7rem;
  font-weight: 800;
  color: #fff;
  margin-bottom: 0.5rem;
  line-height: 1.25;
}
.desktop-beta-lead {
  color: #94a3b8;
  font-size: 0.92rem;
  line-height: 1.5;
  margin-bottom: 1.5rem;
}
.desktop-beta-features {
  margin-bottom: 1.75rem;
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
}
.desktop-beta-feat {
  display: flex;
  align-items: flex-start;
  gap: 0.75rem;
  background: rgba(255, 255, 255, 0.03);
  padding: 0.7rem 0.9rem;
  border-radius: 0.5rem;
  border: 1px solid rgba(255, 255, 255, 0.06);
}
.desktop-beta-feat-icon { font-size: 1.25rem; line-height: 1; }
.desktop-beta-feat-title { font-weight: 700; color: #fbbf24; font-size: 0.85rem; margin-bottom: 0.15rem; }
.desktop-beta-feat-desc { font-size: 0.78rem; color: #cbd5e1; }
.desktop-beta-form {
  display: flex;
  flex-direction: column;
  gap: 1rem;
  background: rgba(0, 0, 0, 0.35);
  padding: 1.25rem;
  border-radius: 0.75rem;
  border: 1px solid rgba(139, 92, 246, 0.2);
}
.desktop-beta-group {
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
  text-align: left;
}
.desktop-beta-label {
  font-size: 0.82rem;
  font-weight: 600;
  color: #c4b5fd;
}
.desktop-beta-input, .desktop-beta-select {
  background: #0f172a;
  border: 1px solid rgba(139, 92, 246, 0.35);
  border-radius: 0.5rem;
  padding: 0.75rem 0.85rem;
  color: #ffffff;
  font-size: 0.9rem;
  outline: none;
  transition: all 0.2s ease;
  font-family: inherit;
  width: 100%;
  box-sizing: border-box;
}
.desktop-beta-input:focus, .desktop-beta-select:focus {
  border-color: #fbbf24;
  box-shadow: 0 0 10px rgba(251, 191, 36, 0.25);
}
.desktop-beta-submit {
  margin-top: 0.5rem;
  width: 100%;
  background: linear-gradient(135deg, #f59e0b 0%, #ec4899 50%, #8b5cf6 100%);
  color: #000;
  font-weight: 800;
  font-size: 0.98rem;
  padding: 0.85rem 1.5rem;
  border-radius: 0.5rem;
  border: none;
  cursor: pointer;
  box-shadow: 0 0 25px rgba(245, 158, 11, 0.4);
  transition: all 0.2s ease;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.5rem;
  font-family: inherit;
}
.desktop-beta-submit:hover:not(:disabled) {
  transform: translateY(-2px);
  box-shadow: 0 0 35px rgba(236, 72, 153, 0.6);
}
.desktop-beta-submit:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  box-shadow: none;
}
.desktop-beta-notice {
  margin-bottom: 1rem;
  background: rgba(245, 158, 11, 0.1);
  border: 1px solid rgba(245, 158, 11, 0.35);
  border-radius: 0.65rem;
  padding: 0.85rem 1rem;
  font-size: 0.82rem;
  color: #fde68a;
  line-height: 1.45;
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
}
.desktop-beta-waitlist-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.4rem;
  background: linear-gradient(135deg, #f59e0b 0%, #ec4899 50%, #8b5cf6 100%);
  color: #000;
  font-weight: 800;
  font-size: 0.85rem;
  padding: 0.55rem 1rem;
  border-radius: 0.45rem;
  text-decoration: none;
  transition: transform 0.2s ease, box-shadow 0.2s ease;
}
.desktop-beta-waitlist-link:hover {
  transform: translateY(-1px);
  box-shadow: 0 0 20px rgba(245, 158, 11, 0.45);
}
.desktop-beta-footer-note {
  text-align: center;
  margin-top: 1rem;
  font-size: 0.75rem;
  color: #64748b;
}

/* Retro Pixel VIP Pass Modal */
.vip-modal-backdrop {
  display: none;
  position: fixed;
  top: 0; left: 0; width: 100vw; height: 100vh;
  background: rgba(3, 5, 12, 0.9);
  backdrop-filter: blur(10px);
  z-index: 99999;
  align-items: center;
  justify-content: center;
  padding: 1.25rem;
}
.vip-modal-backdrop.open {
  display: flex;
  animation: modalFadeIn 0.2s ease-out;
}
@keyframes modalFadeIn {
  from { opacity: 0; transform: scale(0.96); }
  to { opacity: 1; transform: scale(1); }
}
.vip-modal-container {
  background: #080c18;
  border: 3px solid #8b5cf6;
  border-radius: 14px;
  box-shadow: 0 0 50px rgba(139, 92, 246, 0.45), inset 0 0 25px rgba(139, 92, 246, 0.15);
  max-width: 1040px;
  width: 100%;
  padding: 1.5rem;
  position: relative;
  color: #f3f4f6;
}
.vip-modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 2px solid #1f2937;
  padding-bottom: 0.85rem;
  margin-bottom: 1rem;
}
.vip-modal-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.85rem;
  color: #f59e0b;
  letter-spacing: 0.05em;
  display: flex;
  align-items: center;
  gap: 0.5rem;
}
.vip-modal-close {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.75rem;
  background: #ef4444;
  color: #ffffff;
  border: 2px solid #fca5a5;
  border-radius: 4px;
  padding: 0.35rem 0.65rem;
  cursor: pointer;
  box-shadow: 0 0 10px rgba(239, 68, 68, 0.4);
  transition: transform 0.1s ease;
}
.vip-modal-close:hover {
  background: #dc2626;
  transform: scale(1.05);
}
.ticket-canvas-wrap {
  display: flex;
  justify-content: center;
  align-items: center;
  margin: 0.5rem 0 1.25rem 0;
  overflow-x: auto;
  background: #03050c;
  padding: 0.75rem;
  border-radius: 10px;
  border: 1px solid #1f2937;
  position: relative;
}
#vipTicketCanvas {
  max-width: 100%;
  width: 100%;
  height: auto;
  display: block;
  box-shadow: 0 16px 45px rgba(0, 0, 0, 0.85);
  border-radius: 8px;
}
.vip-modal-footer {
  display: flex;
  justify-content: center;
  gap: 1.25rem;
  flex-wrap: wrap;
  margin-top: 0.75rem;
}
.btn-arcade-action {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.72rem;
  padding: 0.85rem 1.4rem;
  border-radius: 6px;
  cursor: pointer;
  border: 2px solid;
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  transition: all 0.15s ease;
  text-transform: uppercase;
}
.btn-arcade-download {
  background: linear-gradient(180deg, #10b981 0%, #059669 100%);
  border-color: #6ee7b7;
  color: #ffffff;
  box-shadow: 0 0 18px rgba(16, 185, 129, 0.45), inset 0 2px 0 rgba(255, 255, 255, 0.4);
}
.btn-arcade-download:hover {
  transform: translateY(-2px);
  box-shadow: 0 0 25px rgba(16, 185, 129, 0.7);
}
.btn-arcade-share {
  background: linear-gradient(180deg, #8b5cf6 0%, #6d28d9 100%);
  border-color: #c4b5fd;
  color: #ffffff;
  box-shadow: 0 0 18px rgba(139, 92, 246, 0.45), inset 0 2px 0 rgba(255, 255, 255, 0.4);
}
.btn-arcade-share:hover {
  transform: translateY(-2px);
  box-shadow: 0 0 25px rgba(139, 92, 246, 0.7);
}
.btn-arcade-twitter {
  background: linear-gradient(180deg, #1d9bf0 0%, #0284c7 100%);
  border-color: #7dd3fc;
  color: #ffffff;
  box-shadow: 0 0 18px rgba(29, 155, 240, 0.45), inset 0 2px 0 rgba(255, 255, 255, 0.4);
}
.btn-arcade-twitter:hover {
  transform: translateY(-2px);
  box-shadow: 0 0 25px rgba(29, 155, 240, 0.75);
}

/* High-Impact Arcade Popup Animation */
.arcade-popup-toast {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%) scale(0);
  background: linear-gradient(135deg, #180d2e 0%, #080314 100%);
  border: 3px solid #fbbf24;
  border-radius: 12px;
  box-shadow: 0 0 50px rgba(251, 191, 36, 0.85), inset 0 0 25px rgba(236, 72, 153, 0.5);
  padding: 1.5rem 2rem;
  text-align: center;
  z-index: 100000;
  pointer-events: none;
  opacity: 0;
  transition: all 0.25s cubic-bezier(0.175, 0.885, 0.32, 1.275);
}
.arcade-popup-toast.show {
  transform: translate(-50%, -50%) scale(1);
  opacity: 1;
}
.arcade-popup-stars {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  color: #fbbf24;
  font-size: 0.9rem;
  letter-spacing: 0.4em;
  margin-bottom: 0.5rem;
  text-shadow: 0 0 10px #fbbf24;
}
.arcade-popup-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  color: #00ff88;
  font-size: 1.15rem;
  letter-spacing: 0.05em;
  margin-bottom: 0.65rem;
  text-shadow: 0 0 15px rgba(0, 255, 136, 0.8);
}
.arcade-popup-sub {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.65rem;
  color: #38bdf8;
  line-height: 1.6;
  margin-bottom: 0.5rem;
}
.arcade-popup-hint {
  font-size: 0.85rem;
  color: #e2e8f0;
  font-weight: 500;
}

/* Supercharged Full-Width GitHub Star CTA Card */
.star-cta-card {
  margin-top: 3.5rem;
  background: linear-gradient(135deg, #111827 0%, #0c101d 60%, #172033 100%);
  border: 2px solid rgba(234, 179, 8, 0.45);
  border-radius: 1rem;
  padding: 2rem 2.5rem;
  box-shadow: 0 15px 35px rgba(0, 0, 0, 0.7), 0 0 25px rgba(234, 179, 8, 0.12);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 2rem;
  flex-wrap: wrap;
  position: relative;
  overflow: hidden;
}
.star-cta-card::before {
  content: "";
  position: absolute;
  top: -50%;
  left: -50%;
  width: 200%;
  height: 200%;
  background: radial-gradient(circle at 80% 20%, rgba(234, 179, 8, 0.08), transparent 40%);
  pointer-events: none;
}
.star-cta-left {
  flex: 1;
  min-width: 280px;
  position: relative;
  z-index: 1;
}
.star-cta-badge {
  display: inline-block;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.6rem;
  color: #facc15;
  background: rgba(234, 179, 8, 0.15);
  border: 1px solid rgba(234, 179, 8, 0.4);
  border-radius: 4px;
  padding: 0.35rem 0.65rem;
  margin-bottom: 0.75rem;
  letter-spacing: 0.05em;
}
.star-cta-title {
  font-size: 1.35rem;
  font-weight: 800;
  color: #ffffff;
  letter-spacing: -0.02em;
  margin-bottom: 0.5rem;
}
.star-cta-sub {
  font-size: 0.88rem;
  color: #9ca3af;
  line-height: 1.5;
}
.star-cta-right {
  display: flex;
  align-items: center;
  position: relative;
  z-index: 1;
}
.btn-github-star-lg {
  background: linear-gradient(180deg, #f59e0b 0%, #d97706 100%);
  color: #0b0f19;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.78rem;
  padding: 1.1rem 1.85rem;
  border: 2px solid #fef08a;
  border-radius: 8px;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 0.85rem;
  box-shadow: 0 0 25px rgba(245, 158, 11, 0.65), inset 0 2px 0 rgba(255, 255, 255, 0.6);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1);
  white-space: nowrap;
}
.btn-github-star-lg:hover {
  transform: translateY(-3px) scale(1.03);
  background: linear-gradient(180deg, #fbbf24 0%, #b45309 100%);
  color: #000000;
  border-color: #ffffff;
  box-shadow: 0 0 35px rgba(245, 158, 11, 0.95), inset 0 2px 0 rgba(255, 255, 255, 0.8);
}
.star-badge-counter {
  background: #000000;
  color: #fbbf24;
  font-size: 0.6rem;
  padding: 0.25rem 0.5rem;
  border-radius: 4px;
  border: 1px solid #fbbf24;
}
.github-svg-icon {
  flex-shrink: 0;
}
"""

CANVAS_ANIMATION_JS = r"""
(function() {
  const canvas = document.getElementById('bouncerCanvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  ctx.imageSmoothingEnabled = false;

  let cssWidth = 0;
  let cssHeight = 280;

  function resize() {
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    cssWidth = rect.width || canvas.parentElement.clientWidth || 1160;
    cssHeight = rect.height || canvas.parentElement.clientHeight || 280;
    canvas.width = Math.floor(cssWidth * dpr);
    canvas.height = Math.floor(cssHeight * dpr);
    if (ctx.resetTransform) ctx.resetTransform();
    else ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.scale(dpr, dpr);
    ctx.imageSmoothingEnabled = false;
  }
  resize();
  window.addEventListener('resize', resize);

  // Pre-load / cache bouncer animated GIFs in memory for 0ms flicker-free swapping
  if (window.BANNER_STOP) { const i1 = new Image(); i1.src = window.BANNER_STOP; }
  if (window.BANNER_GO) { const i2 = new Image(); i2.src = window.BANNER_GO; }
  if (window.BANNER_REST) { const i3 = new Image(); i3.src = window.BANNER_REST; }

  const packets = [
    { text: "RAW_STDERR", isGreen: false, x: 120, y: 135, vx: 4.2, h: 24, sparkleTimer: 0 },
    { text: "TIER_1_LOCKED", isGreen: true, x: 380, y: 155, vx: 4.6, h: 24, sparkleTimer: 0 }
  ];
  const particles = [];
  const shockwaves = [];
  const bursts = [];
  const floatingScores = [];

  const RED_TEXTS = ["DUPLICATE_LOGS", "ERROR_TRASH", "VERBOSE_TRACE", "RAW_STDERR", "400_LINES_TEST", "STACK_DUMP.LOG", "UNCACHED_AST"];
  const GREEN_TEXTS = ["ADR_GENERATOR", "COMPRESSED_AST", "MCP_VALID", "SURGICAL_PATCH", "DECISION_NOTE", "TIER_1_LOCKED"];

  let spawnCooldown = 15;
  let spawnCount = 2;

  function spawnPacket() {
    const isGreen = (spawnCount % 3 === 2);
    spawnCount++;
    const text = isGreen ? 
      GREEN_TEXTS[Math.floor(Math.random() * GREEN_TEXTS.length)] : 
      RED_TEXTS[Math.floor(Math.random() * RED_TEXTS.length)];
    
    // Y position centered around the bouncer's hand level in the banner
    const yPos = cssHeight * (0.42 + Math.random() * 0.16);

    packets.push({
      text: text,
      isGreen: isGreen,
      x: -160,
      y: yPos,
      vx: 3.8 + Math.random() * 1.6,
      h: 24,
      sparkleTimer: 0
    });
  }

  // Truthful KPI Metrics: Strictly bound to real .tokenbouncer/stats.json telemetry
  function addTokensSaved(amount) {
    // No-op to preserve truthful metrics without arcade inflation
  }

  function triggerBounceVFX(x, y) {

    // 1. Comic burst badge
    const burstLabels = ["💥 BOUNCED!", "🚫 REJECTED!", "⛔ NO ENTRY!"];
    bursts.push({
      text: burstLabels[Math.floor(Math.random() * burstLabels.length)],
      x: x,
      y: y - 25,
      life: 28,
      maxLife: 28,
      scale: 0.6
    });

    // 2. Expanding shockwave rings
    shockwaves.push({ x: x, y: y, r: 6, maxR: 55, alpha: 1.0, color: '#ef4444' });
    shockwaves.push({ x: x, y: y, r: 2, maxR: 75, alpha: 0.8, color: '#f59e0b' });

    // 3. Shattered red/amber pixel debris scattering backwards
    for (let i = 0; i < 30; i++) {
      const angle = Math.PI * 0.75 + (Math.random() - 0.5) * 1.6;
      const speed = 2 + Math.random() * 6;
      particles.push({
        x: x,
        y: y,
        vx: Math.cos(angle) * speed,
        vy: Math.sin(angle) * speed - 1.2,
        size: 2 + Math.floor(Math.random() * 3),
        color: ['#ef4444', '#f87171', '#f59e0b', '#fbbf24', '#ffffff'][i % 5],
        life: 25 + Math.random() * 20,
        maxLife: 45
      });
    }
  }

  function triggerPassVFX(x, y) {

    // Confetti into VIP club doorway
    for (let i = 0; i < 24; i++) {
      const angle = (Math.random() - 0.5) * Math.PI;
      const speed = 1.5 + Math.random() * 4.5;
      particles.push({
        x: x,
        y: y,
        vx: Math.cos(angle) * speed + 1.2,
        vy: Math.sin(angle) * speed - 1.0,
        size: 2 + Math.floor(Math.random() * 3),
        color: ['#10b981', '#34d399', '#06b6d4', '#67e8f9', '#fbbf24'][i % 5],
        life: 30 + Math.random() * 20,
        maxLife: 50
      });
    }

    // Floating score pops
    floatingScores.push({
      text: '+TOKEN SAVED!',
      x: x - 20,
      y: y - 10,
      vy: -1.2,
      color: '#00ff88',
      alpha: 1.0
    });
    floatingScores.push({
      text: '+100',
      x: x + 15,
      y: y + 8,
      vy: -1.5,
      color: '#fbbf24',
      alpha: 1.0
    });
  }

  const bouncerImg = document.getElementById('bannerBouncer');
  const doorImg = document.getElementById('bannerClubDoor');
  let bouncerState = 'REST';
  let bouncerResetTimer = 0;

  function setBouncerPose(pose) {
    if (!bouncerImg) return;
    if (pose === 'STOP') {
      if (bouncerState !== 'STOP' && window.BANNER_STOP) {
        bouncerImg.src = window.BANNER_STOP;
      }
      bouncerState = 'STOP';
      bouncerResetTimer = 120; // hold palm push for ~2.0s (matches full 26-frame duration)
    } else if (pose === 'GO') {
      if (bouncerState !== 'GO' && window.BANNER_GO) {
        bouncerImg.src = window.BANNER_GO;
      }
      bouncerState = 'GO';
      bouncerResetTimer = 70; // hold welcoming gesture for ~1.16s (matches full 14-frame duration, eliminates jumping hand)
    } else if (pose === 'REST' && bouncerState !== 'REST') {
      if (window.BANNER_REST) {
        bouncerImg.src = window.BANNER_REST;
      }
      bouncerState = 'REST';
    }
  }

  function update() {
    spawnCooldown--;
    if (spawnCooldown <= 0) {
      spawnPacket();
      spawnCooldown = 45 + Math.floor(Math.random() * 35);
    }

    // Dynamic hand impact point calculated directly from the bouncer's DOM position
    let deflectionX = cssWidth * 0.62;
    let doorwayX = cssWidth * 0.88;

    if (bouncerImg && canvas) {
      const bRect = bouncerImg.getBoundingClientRect();
      const cRect = canvas.getBoundingClientRect();
      if (bRect && cRect && cRect.width > 0) {
        // Bouncer hand is at the left side of his bounding box
        deflectionX = (bRect.left - cRect.left) + bRect.width * 0.09;
      }
    }

    if (doorImg && canvas) {
      const dRect = doorImg.getBoundingClientRect();
      const cRect = canvas.getBoundingClientRect();
      if (dRect && cRect && cRect.width > 0) {
        doorwayX = (dRect.left - cRect.left) + dRect.width * 0.42;
      }
    }

    // Pose timer countdown
    if (bouncerResetTimer > 0) {
      bouncerResetTimer--;
      if (bouncerResetTimer <= 0) {
        setBouncerPose('REST');
      }
    }

    // Update packets
    for (let i = packets.length - 1; i >= 0; i--) {
      const p = packets[i];
      p.x += p.vx;

      // Green particle trail
      if (p.isGreen) {
        p.sparkleTimer++;
        if (p.sparkleTimer % 3 === 0) {
          particles.push({
            x: p.x,
            y: p.y + 10 + (Math.random() - 0.5) * 6,
            vx: -0.8 - Math.random() * 0.8,
            vy: (Math.random() - 0.5) * 0.6,
            size: 2,
            color: (Math.random() > 0.5) ? '#10b981' : '#38bdf8',
            life: 14,
            maxLife: 14
          });
        }
      }

      // Check anticipation pose:
      // When red packet is within 80px of deflection point, bouncer raises hand into STOP pose
      if (!p.isGreen && p.x >= deflectionX - 80 && p.x < deflectionX) {
        setBouncerPose('STOP');
      }

      // When green packet is within 70px of deflection point, bouncer gestures welcomingly into GO pose
      if (p.isGreen && p.x >= deflectionX - 70 && p.x < doorwayX) {
        setBouncerPose('GO');
      }

      // Check Red deflection
      if (!p.isGreen && p.x >= deflectionX) {
        triggerBounceVFX(deflectionX, p.y + 10);
        setBouncerPose('STOP');
        packets.splice(i, 1);
        continue;
      }

      // Check Green passage into doorway
      if (p.isGreen && p.x >= doorwayX) {
        triggerPassVFX(doorwayX, p.y + 10);
        packets.splice(i, 1);
        continue;
      }

      // Despawn offscreen
      if (p.x > cssWidth + 100) {
        packets.splice(i, 1);
      }
    }

    // Update particles
    for (let i = particles.length - 1; i >= 0; i--) {
      const pt = particles[i];
      pt.x += pt.vx;
      pt.y += pt.vy;
      pt.vy += 0.12; // slight gravity
      pt.life--;
      if (pt.life <= 0) {
        particles.splice(i, 1);
      }
    }

    // Update shockwaves
    for (let i = shockwaves.length - 1; i >= 0; i--) {
      const sw = shockwaves[i];
      sw.r += 2.5;
      sw.alpha = Math.max(0, 1 - (sw.r / sw.maxR));
      if (sw.r >= sw.maxR) {
        shockwaves.splice(i, 1);
      }
    }

    // Update comic bursts
    for (let i = bursts.length - 1; i >= 0; i--) {
      const b = bursts[i];
      b.life--;
      b.scale = Math.min(1.2, b.scale + 0.04);
      if (b.life <= 0) {
        bursts.splice(i, 1);
      }
    }

    // Update floating scores
    for (let i = floatingScores.length - 1; i >= 0; i--) {
      const fs = floatingScores[i];
      fs.y += fs.vy;
      fs.alpha -= 0.022;
      if (fs.alpha <= 0) {
        floatingScores.splice(i, 1);
      }
    }
  }

  function render() {
    ctx.clearRect(0, 0, cssWidth, cssHeight);

    // 1. Draw Shockwave Rings
    for (const sw of shockwaves) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(sw.x, sw.y, sw.r, 0, Math.PI * 2);
      ctx.strokeStyle = sw.color;
      ctx.globalAlpha = sw.alpha;
      ctx.lineWidth = 3;
      ctx.stroke();
      ctx.restore();
    }

    // 2. Draw Flying Packets
    for (const p of packets) {
      ctx.save();
      ctx.font = "bold 11px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace";
      const textMetrics = ctx.measureText(p.text);
      const textW = textMetrics.width;
      const padX = 10;
      const boxW = textW + padX * 2;
      const boxH = 22;

      // Box shadow glow
      ctx.shadowColor = p.isGreen ? '#10b981' : '#ef4444';
      ctx.shadowBlur = 12;

      // Box background
      ctx.fillStyle = p.isGreen ? 'rgba(6, 78, 59, 0.92)' : 'rgba(127, 29, 29, 0.92)';
      ctx.fillRect(p.x, p.y, boxW, boxH);

      // Pixel border
      ctx.strokeStyle = p.isGreen ? '#34d399' : '#f87171';
      ctx.lineWidth = 2;
      ctx.strokeRect(p.x, p.y, boxW, boxH);

      // Text
      ctx.shadowBlur = 0;
      ctx.fillStyle = '#ffffff';
      ctx.fillText(p.text, p.x + padX, p.y + 15);

      ctx.restore();
    }

    // 3. Draw Particles
    for (const pt of particles) {
      ctx.save();
      const alpha = pt.life / pt.maxLife;
      ctx.globalAlpha = alpha;
      ctx.fillStyle = pt.color;
      ctx.shadowColor = pt.color;
      ctx.shadowBlur = 6;
      ctx.fillRect(Math.floor(pt.x), Math.floor(pt.y), pt.size, pt.size);
      ctx.restore();
    }

    // 4. Draw Comic Starburst Badges
    for (const b of bursts) {
      ctx.save();
      const alpha = b.life / b.maxLife;
      ctx.globalAlpha = alpha;
      ctx.translate(b.x, b.y);
      ctx.scale(b.scale, b.scale);

      // Comic Starburst Polygon
      ctx.beginPath();
      const points = 10;
      const rOuter = 38;
      const rInner = 20;
      for (let i = 0; i < points * 2; i++) {
        const r = (i % 2 === 0) ? rOuter : rInner;
        const angle = (i * Math.PI) / points;
        const px = Math.cos(angle) * r;
        const py = Math.sin(angle) * r;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
      ctx.fillStyle = '#ef4444';
      ctx.shadowColor = '#f59e0b';
      ctx.shadowBlur = 18;
      ctx.fill();
      ctx.strokeStyle = '#fef08a';
      ctx.lineWidth = 2.5;
      ctx.stroke();

      // Text
      ctx.shadowBlur = 0;
      ctx.font = "bold 9px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace";
      ctx.fillStyle = '#ffffff';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(b.text, 0, 0);

      ctx.restore();
    }

    // 5. Draw Floating Scores
    for (const fs of floatingScores) {
      ctx.save();
      ctx.globalAlpha = Math.max(0, fs.alpha);
      ctx.font = "bold 11px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace";
      ctx.fillStyle = fs.color;
      ctx.shadowColor = fs.color;
      ctx.shadowBlur = 8;
      ctx.fillText(fs.text, fs.x, fs.y);
      ctx.restore();
    }
  }

  function loop() {
    if (!document.hidden) {
      update();
      render();
    }
    requestAnimationFrame(loop);
  }

  requestAnimationFrame(loop);
})();
"""

TICKET_GENERATOR_JS = r"""
// QR Code Generator for JavaScript (Client-side, Zero-Dependency)
// Copyright (c) 2009 Kazuhiko Arase — Licensed under the MIT License
// The word "QR Code" is registered trademark of DENSO WAVE INCORPORATED
(function() {
  function QR8bitByte(data) {
    this.mode = 4;
    this.data = data;
  }
  QR8bitByte.prototype = {
    getLength: function() { return this.data.length; },
    write: function(buffer) {
      for (var i = 0; i < this.data.length; i++) {
        buffer.put(this.data.charCodeAt(i), 8);
      }
    }
  };

  function QRCodeModel(typeNumber, errorCorrectLevel) {
    this.typeNumber = typeNumber;
    this.errorCorrectLevel = errorCorrectLevel;
    this.modules = null;
    this.moduleCount = 0;
    this.dataCache = null;
    this.dataList = [];
  }
  QRCodeModel.prototype = {
    addData: function(data) {
      this.dataList.push(new QR8bitByte(data));
      this.dataCache = null;
    },
    isDark: function(row, col) {
      if (row < 0 || this.moduleCount <= row || col < 0 || this.moduleCount <= col) {
        throw new Error(row + "," + col);
      }
      return this.modules[row][col];
    },
    getModuleCount: function() { return this.moduleCount; },
    make: function() {
      if (this.typeNumber < 1) {
        var typeNumber = 1;
        for (; typeNumber < 40; typeNumber++) {
          var rsBlocks = QRRSBlock.getRSBlocks(typeNumber, this.errorCorrectLevel);
          var buffer = new QRBitBuffer();
          var totalDataCount = 0;
          for (var i = 0; i < rsBlocks.length; i++) {
            totalDataCount += rsBlocks[i].dataCount;
          }
          for (var i = 0; i < this.dataList.length; i++) {
            var data = this.dataList[i];
            buffer.put(data.mode, 4);
            buffer.put(data.getLength(), QRUtil.getLengthInBits(data.mode, typeNumber));
            data.write(buffer);
          }
          if (buffer.getLengthInBits() <= totalDataCount * 8) break;
        }
        this.typeNumber = typeNumber;
      }
      this.makeImpl(false, this.getBestMaskPattern());
    },
    makeImpl: function(test, maskPattern) {
      this.moduleCount = this.typeNumber * 4 + 17;
      this.modules = new Array(this.moduleCount);
      for (var row = 0; row < this.moduleCount; row++) {
        this.modules[row] = new Array(this.moduleCount);
        for (var col = 0; col < this.moduleCount; col++) {
          this.modules[row][col] = null;
        }
      }
      this.setupPositionProbePattern(0, 0);
      this.setupPositionProbePattern(this.moduleCount - 7, 0);
      this.setupPositionProbePattern(0, this.moduleCount - 7);
      this.setupPositionAdjustPattern();
      this.setupTimingPattern();
      this.setupTypeInfo(test, maskPattern);
      if (this.typeNumber >= 7) {
        this.setupTypeNumber(test);
      }
      if (this.dataCache == null) {
        this.dataCache = QRCodeModel.createData(this.typeNumber, this.errorCorrectLevel, this.dataList);
      }
      this.mapData(this.dataCache, maskPattern);
    },
    setupPositionProbePattern: function(row, col) {
      for (var r = -1; r <= 7; r++) {
        if (row + r <= -1 || this.moduleCount <= row + r) continue;
        for (var c = -1; c <= 7; c++) {
          if (col + c <= -1 || this.moduleCount <= col + c) continue;
          if ((0 <= r && r <= 6 && (c == 0 || c == 6)) ||
              (0 <= c && c <= 6 && (r == 0 || r == 6)) ||
              (2 <= r && r <= 4 && 2 <= c && c <= 4)) {
            this.modules[row + r][col + c] = true;
          } else {
            this.modules[row + r][col + c] = false;
          }
        }
      }
    },
    getBestMaskPattern: function() {
      var minLostPoint = 0;
      var pattern = 0;
      for (var i = 0; i < 8; i++) {
        this.makeImpl(true, i);
        var lostPoint = QRUtil.getLostPoint(this);
        if (i == 0 || minLostPoint > lostPoint) {
          minLostPoint = lostPoint;
          pattern = i;
        }
      }
      return pattern;
    },
    setupTimingPattern: function() {
      for (var r = 8; r < this.moduleCount - 8; r++) {
        if (this.modules[r][6] != null) continue;
        this.modules[r][6] = (r % 2 == 0);
      }
      for (var c = 8; c < this.moduleCount - 8; c++) {
        if (this.modules[6][c] != null) continue;
        this.modules[6][c] = (c % 2 == 0);
      }
    },
    setupPositionAdjustPattern: function() {
      var pos = QRUtil.getPatternPosition(this.typeNumber);
      for (var i = 0; i < pos.length; i++) {
        for (var j = 0; j < pos.length; j++) {
          var row = pos[i];
          var col = pos[j];
          if (this.modules[row][col] != null) continue;
          for (var r = -2; r <= 2; r++) {
            for (var c = -2; c <= 2; c++) {
              if (r == -2 || r == 2 || c == -2 || c == 2 || (r == 0 && c == 0)) {
                this.modules[row + r][col + c] = true;
              } else {
                this.modules[row + r][col + c] = false;
              }
            }
          }
        }
      }
    },
    setupTypeNumber: function(test) {
      var bits = QRUtil.getBCHTypeNumber(this.typeNumber);
      for (var i = 0; i < 18; i++) {
        var mod = (!test && ((bits >> i) & 1) == 1);
        this.modules[Math.floor(i / 3)][i % 3 + this.moduleCount - 8 - 3] = mod;
      }
      for (var i = 0; i < 18; i++) {
        var mod = (!test && ((bits >> i) & 1) == 1);
        this.modules[i % 3 + this.moduleCount - 8 - 3][Math.floor(i / 3)] = mod;
      }
    },
    setupTypeInfo: function(test, maskPattern) {
      var data = (this.errorCorrectLevel << 3) | maskPattern;
      var bits = QRUtil.getBCHTypeInfo(data);
      for (var i = 0; i < 15; i++) {
        var mod = (!test && ((bits >> i) & 1) == 1);
        if (i < 6) {
          this.modules[i][8] = mod;
        } else if (i < 8) {
          this.modules[i + 1][8] = mod;
        } else {
          this.modules[this.moduleCount - 15 + i][8] = mod;
        }
      }
      for (var i = 0; i < 15; i++) {
        var mod = (!test && ((bits >> i) & 1) == 1);
        if (i < 8) {
          this.modules[8][this.moduleCount - i - 1] = mod;
        } else if (i < 9) {
          this.modules[8][15 - i - 1 + 1] = mod;
        } else {
          this.modules[8][15 - i - 1] = mod;
        }
      }
      this.modules[this.moduleCount - 8][8] = (!test);
    },
    mapData: function(data, maskPattern) {
      var inc = -1;
      var row = this.moduleCount - 1;
      var bitIndex = 7;
      var byteIndex = 0;
      for (var col = this.moduleCount - 1; col > 0; col -= 2) {
        if (col == 6) col--;
        while (true) {
          for (var c = 0; c < 2; c++) {
            if (this.modules[row][col - c] == null) {
              var dark = false;
              if (byteIndex < data.length) {
                dark = (((data[byteIndex] >>> bitIndex) & 1) == 1);
              }
              var mask = QRUtil.getMask(maskPattern, row, col - c);
              if (mask) dark = !dark;
              this.modules[row][col - c] = dark;
              bitIndex--;
              if (bitIndex == -1) {
                byteIndex++;
                bitIndex = 7;
              }
            }
          }
          row += inc;
          if (row < 0 || this.moduleCount <= row) {
            row -= inc;
            inc = -inc;
            break;
          }
        }
      }
    }
  };

  QRCodeModel.createData = function(typeNumber, errorCorrectLevel, dataList) {
    var rsBlocks = QRRSBlock.getRSBlocks(typeNumber, errorCorrectLevel);
    var buffer = new QRBitBuffer();
    for (var i = 0; i < dataList.length; i++) {
      var data = dataList[i];
      buffer.put(data.mode, 4);
      buffer.put(data.getLength(), QRUtil.getLengthInBits(data.mode, typeNumber));
      data.write(buffer);
    }
    var totalDataCount = 0;
    for (var i = 0; i < rsBlocks.length; i++) {
      totalDataCount += rsBlocks[i].dataCount;
    }
    if (buffer.getLengthInBits() > totalDataCount * 8) {
      throw new Error("code length overflow. (" + buffer.getLengthInBits() + ">" + (totalDataCount * 8) + ")");
    }
    if (buffer.getLengthInBits() + 4 <= totalDataCount * 8) {
      buffer.put(0, 4);
    }
    while (buffer.getLengthInBits() % 8 != 0) {
      buffer.putBit(false);
    }
    while (true) {
      if (buffer.getLengthInBits() >= totalDataCount * 8) break;
      buffer.put(0xec, 8);
      if (buffer.getLengthInBits() >= totalDataCount * 8) break;
      buffer.put(0x11, 8);
    }
    return QRCodeModel.createBytes(buffer, rsBlocks);
  };

  QRCodeModel.createBytes = function(buffer, rsBlocks) {
    var offset = 0;
    var maxDcCount = 0;
    var maxEcCount = 0;
    var dcdata = new Array(rsBlocks.length);
    var ecdata = new Array(rsBlocks.length);
    for (var r = 0; r < rsBlocks.length; r++) {
      var dcCount = rsBlocks[r].dataCount;
      var ecCount = rsBlocks[r].totalCount - dcCount;
      maxDcCount = Math.max(maxDcCount, dcCount);
      maxEcCount = Math.max(maxEcCount, ecCount);
      dcdata[r] = new Array(dcCount);
      for (var i = 0; i < dcdata[r].length; i++) {
        dcdata[r][i] = 0xff & buffer.buffer[i + offset];
      }
      offset += dcCount;
      var rsPoly = QRUtil.getErrorCorrectPolynomial(ecCount);
      var rawPoly = new QRPolynomial(dcdata[r], rsPoly.getLength() - 1);
      var modPoly = rawPoly.mod(rsPoly);
      ecdata[r] = new Array(rsPoly.getLength() - 1);
      for (var i = 0; i < ecdata[r].length; i++) {
        var modIndex = i + modPoly.getLength() - ecdata[r].length;
        ecdata[r][i] = (modIndex >= 0) ? modPoly.get(modIndex) : 0;
      }
    }
    var totalCodeCount = 0;
    for (var i = 0; i < rsBlocks.length; i++) {
      totalCodeCount += rsBlocks[i].totalCount;
    }
    var data = new Array(totalCodeCount);
    var index = 0;
    for (var i = 0; i < maxDcCount; i++) {
      for (var r = 0; r < rsBlocks.length; r++) {
        if (i < dcdata[r].length) {
          data[index++] = dcdata[r][i];
        }
      }
    }
    for (var i = 0; i < maxEcCount; i++) {
      for (var r = 0; r < rsBlocks.length; r++) {
        if (i < ecdata[r].length) {
          data[index++] = ecdata[r][i];
        }
      }
    }
    return data;
  };

  var QRUtil = {
    PATTERN_POSITION_TABLE: [
      [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34],
      [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50], [6, 30, 54],
      [6, 32, 58], [6, 34, 62], [6, 26, 46, 66], [6, 26, 48, 70]
    ],
    G15: (1 << 10) | (1 << 8) | (1 << 5) | (1 << 4) | (1 << 2) | (1 << 1) | (1 << 0),
    G18: (1 << 12) | (1 << 11) | (1 << 10) | (1 << 9) | (1 << 8) | (1 << 5) | (1 << 2) | (1 << 0),
    G15_MASK: (1 << 14) | (1 << 12) | (1 << 10) | (1 << 4) | (1 << 1),
    getBCHTypeInfo: function(data) {
      var d = data << 10;
      while (QRUtil.getBCHDigit(d) - QRUtil.getBCHDigit(QRUtil.G15) >= 0) {
        d ^= (QRUtil.G15 << (QRUtil.getBCHDigit(d) - QRUtil.getBCHDigit(QRUtil.G15)));
      }
      return ((data << 10) | d) ^ QRUtil.G15_MASK;
    },
    getBCHTypeNumber: function(data) {
      var d = data << 12;
      while (QRUtil.getBCHDigit(d) - QRUtil.getBCHDigit(QRUtil.G18) >= 0) {
        d ^= (QRUtil.G18 << (QRUtil.getBCHDigit(d) - QRUtil.getBCHDigit(QRUtil.G18)));
      }
      return (data << 12) | d;
    },
    getBCHDigit: function(data) {
      var digit = 0;
      while (data != 0) {
        digit++;
        data >>>= 1;
      }
      return digit;
    },
    getPatternPosition: function(typeNumber) {
      return QRUtil.PATTERN_POSITION_TABLE[typeNumber - 1] || [];
    },
    getMask: function(maskPattern, i, j) {
      switch (maskPattern) {
        case 0: return (i + j) % 2 == 0;
        case 1: return i % 2 == 0;
        case 2: return j % 3 == 0;
        case 3: return (i + j) % 3 == 0;
        case 4: return (Math.floor(i / 2) + Math.floor(j / 3)) % 2 == 0;
        case 5: return (i * j) % 2 + (i * j) % 3 == 0;
        case 6: return ((i * j) % 2 + (i * j) % 3) % 2 == 0;
        case 7: return ((i * j) % 3 + (i + j) % 2) % 2 == 0;
        default: return (i + j) % 2 == 0;
      }
    },
    getErrorCorrectPolynomial: function(errorCorrectLength) {
      var a = new QRPolynomial([1], 0);
      for (var i = 0; i < errorCorrectLength; i++) {
        a = a.multiply(new QRPolynomial([1, QRMath.gexp(i)], 0));
      }
      return a;
    },
    getLengthInBits: function(mode, type) {
      if (1 <= type && type < 10) {
        switch (mode) {
          case 1: return 10;
          case 2: return 9;
          case 4: return 8;
          case 8: return 8;
          default: throw new Error("mode:" + mode);
        }
      } else if (type < 27) {
        switch (mode) {
          case 1: return 12;
          case 2: return 11;
          case 4: return 16;
          case 8: return 10;
          default: throw new Error("mode:" + mode);
        }
      } else {
        switch (mode) {
          case 1: return 14;
          case 2: return 13;
          case 4: return 16;
          case 8: return 12;
          default: throw new Error("mode:" + mode);
        }
      }
    },
    getLostPoint: function(qrCode) {
      var moduleCount = qrCode.getModuleCount();
      var lostPoint = 0;
      for (var row = 0; row < moduleCount; row++) {
        for (var col = 0; col < moduleCount; col++) {
          var sameCount = 0;
          var dark = qrCode.isDark(row, col);
          for (var r = -1; r <= 1; r++) {
            if (row + r < 0 || moduleCount <= row + r) continue;
            for (var c = -1; c <= 1; c++) {
              if (col + c < 0 || moduleCount <= col + c) continue;
              if (r == 0 && c == 0) continue;
              if (dark == qrCode.isDark(row + r, col + c)) sameCount++;
            }
          }
          if (sameCount > 5) lostPoint += (3 + sameCount - 5);
        }
      }
      for (var row = 0; row < moduleCount - 1; row++) {
        for (var col = 0; col < moduleCount - 1; col++) {
          var count = 0;
          if (qrCode.isDark(row, col)) count++;
          if (qrCode.isDark(row + 1, col)) count++;
          if (qrCode.isDark(row, col + 1)) count++;
          if (qrCode.isDark(row + 1, col + 1)) count++;
          if (count == 0 || count == 4) lostPoint += 3;
        }
      }
      for (var row = 0; row < moduleCount; row++) {
        for (var col = 0; col < moduleCount - 6; col++) {
          if (qrCode.isDark(row, col) && !qrCode.isDark(row, col + 1) && qrCode.isDark(row, col + 2) &&
              qrCode.isDark(row, col + 3) && qrCode.isDark(row, col + 4) && !qrCode.isDark(row, col + 5) &&
              qrCode.isDark(row, col + 6)) {
            lostPoint += 40;
          }
        }
      }
      for (var col = 0; col < moduleCount; col++) {
        for (var row = 0; row < moduleCount - 6; row++) {
          if (qrCode.isDark(row, col) && !qrCode.isDark(row + 1, col) && qrCode.isDark(row + 2, col) &&
              qrCode.isDark(row + 3, col) && qrCode.isDark(row + 4, col) && !qrCode.isDark(row + 5, col) &&
              qrCode.isDark(row + 6, col)) {
            lostPoint += 40;
          }
        }
      }
      var darkCount = 0;
      for (var col = 0; col < moduleCount; col++) {
        for (var row = 0; row < moduleCount; row++) {
          if (qrCode.isDark(row, col)) darkCount++;
        }
      }
      var ratio = Math.abs(100 * darkCount / moduleCount / moduleCount - 50) / 5;
      lostPoint += ratio * 10;
      return lostPoint;
    }
  };

  var QRMath = {
    glog: function(n) {
      if (n < 1) throw new Error("glog(" + n + ")");
      return QRMath.LOG_TABLE[n];
    },
    gexp: function(n) {
      while (n < 0) n += 255;
      while (n >= 255) n -= 255;
      return QRMath.EXP_TABLE[n];
    },
    EXP_TABLE: new Array(256),
    LOG_TABLE: new Array(256)
  };
  for (var i = 0; i < 8; i++) QRMath.EXP_TABLE[i] = 1 << i;
  for (var i = 8; i < 256; i++) {
    QRMath.EXP_TABLE[i] = QRMath.EXP_TABLE[i - 4] ^ QRMath.EXP_TABLE[i - 5] ^ QRMath.EXP_TABLE[i - 6] ^ QRMath.EXP_TABLE[i - 8];
  }
  for (var i = 0; i < 255; i++) QRMath.LOG_TABLE[QRMath.EXP_TABLE[i]] = i;

  function QRPolynomial(num, shift) {
    if (num.length == undefined) throw new Error(num.length + "/" + shift);
    var offset = 0;
    while (offset < num.length && num[offset] == 0) offset++;
    this.num = new Array(num.length - offset + shift);
    for (var i = 0; i < num.length - offset; i++) this.num[i] = num[i + offset];
  }
  QRPolynomial.prototype = {
    get: function(index) { return this.num[index]; },
    getLength: function() { return this.num.length; },
    multiply: function(e) {
      var num = new Array(this.getLength() + e.getLength() - 1);
      for (var i = 0; i < this.getLength(); i++) {
        for (var j = 0; j < e.getLength(); j++) {
          num[i + j] ^= QRMath.gexp(QRMath.glog(this.get(i)) + QRMath.glog(e.get(j)));
        }
      }
      return new QRPolynomial(num, 0);
    },
    mod: function(e) {
      if (this.getLength() - e.getLength() < 0) return this;
      var ratio = QRMath.glog(this.get(0)) - QRMath.glog(e.get(0));
      var num = new Array(this.getLength());
      for (var i = 0; i < this.getLength(); i++) num[i] = this.get(i);
      for (var i = 0; i < e.getLength(); i++) {
        num[i] ^= QRMath.gexp(QRMath.glog(e.get(i)) + ratio);
      }
      return new QRPolynomial(num, 0).mod(e);
    }
  };

  function QRRSBlock(totalCount, dataCount) {
    this.totalCount = totalCount;
    this.dataCount = dataCount;
  }
  QRRSBlock.RS_BLOCK_TABLE = [
    [1, 26, 19], [1, 26, 16], [1, 26, 13], [1, 26, 9],
    [1, 44, 34], [1, 44, 28], [1, 44, 22], [1, 44, 16],
    [1, 70, 55], [1, 70, 44], [2, 35, 17], [2, 35, 13],
    [1, 100, 80], [2, 50, 32], [2, 50, 24], [4, 25, 9],
    [1, 134, 108], [2, 67, 43], [2, 33, 15, 2, 34, 16], [2, 33, 11, 2, 34, 12],
    [2, 86, 68], [4, 43, 27], [4, 43, 19], [4, 43, 15],
    [2, 98, 78], [4, 49, 31], [2, 32, 14, 4, 33, 15], [4, 39, 13, 1, 40, 14],
    [2, 121, 97], [2, 60, 38, 2, 61, 39], [4, 40, 18, 2, 41, 19], [4, 40, 14, 2, 41, 15],
    [2, 146, 116], [3, 58, 36, 2, 59, 37], [4, 36, 16, 4, 37, 17], [4, 36, 12, 4, 37, 13],
    [2, 86, 68, 2, 87, 69], [4, 69, 43, 1, 70, 44], [6, 43, 19, 2, 44, 20], [6, 43, 15, 2, 44, 16]
  ];
  QRRSBlock.getRSBlocks = function(typeNumber, errorCorrectLevel) {
    var rsBlock = QRRSBlock.getRsBlockTable(typeNumber, errorCorrectLevel);
    var length = rsBlock.length / 3;
    var list = [];
    for (var i = 0; i < length; i++) {
      var count = rsBlock[i * 3 + 0];
      var totalCount = rsBlock[i * 3 + 1];
      var dataCount = rsBlock[i * 3 + 2];
      for (var j = 0; j < count; j++) {
        list.push(new QRRSBlock(totalCount, dataCount));
      }
    }
    return list;
  };
  QRRSBlock.getRsBlockTable = function(typeNumber, errorCorrectLevel) {
    switch (errorCorrectLevel) {
      case 1: return QRRSBlock.RS_BLOCK_TABLE[(typeNumber - 1) * 4 + 0];
      case 0: return QRRSBlock.RS_BLOCK_TABLE[(typeNumber - 1) * 4 + 1];
      case 3: return QRRSBlock.RS_BLOCK_TABLE[(typeNumber - 1) * 4 + 2];
      case 2: return QRRSBlock.RS_BLOCK_TABLE[(typeNumber - 1) * 4 + 3];
      default: return QRRSBlock.RS_BLOCK_TABLE[(typeNumber - 1) * 4 + 1];
    }
  };

  function QRBitBuffer() {
    this.buffer = [];
    this.length = 0;
  }
  QRBitBuffer.prototype = {
    get: function(index) {
      var bufIndex = Math.floor(index / 8);
      return ((this.buffer[bufIndex] >>> (7 - index % 8)) & 1) == 1;
    },
    put: function(num, length) {
      for (var i = 0; i < length; i++) {
        this.putBit(((num >>> (length - i - 1)) & 1) == 1);
      }
    },
    getLengthInBits: function() { return this.length; },
    putBit: function(bit) {
      var bufIndex = Math.floor(this.length / 8);
      if (this.buffer.length <= bufIndex) {
        this.buffer.push(0);
      }
      if (bit) {
        this.buffer[bufIndex] |= (0x80 >>> (this.length % 8));
      }
      this.length++;
    }
  };

  window.qrcode = function(typeNumber, errorCorrectLevel) {
    var ec = 0; // M
    if (errorCorrectLevel === 'L' || errorCorrectLevel === 1) ec = 1;
    if (errorCorrectLevel === 'M' || errorCorrectLevel === 0) ec = 0;
    if (errorCorrectLevel === 'Q' || errorCorrectLevel === 3) ec = 3;
    if (errorCorrectLevel === 'H' || errorCorrectLevel === 2) ec = 2;
    return new QRCodeModel(typeNumber || 0, ec);
  };
})();

function drawVipPassTicket(canvas) {
  const ctx = canvas.getContext('2d');
  ctx.imageSmoothingEnabled = false;

  const w = 1000;
  const h = 500;
  canvas.width = w;
  canvas.height = h;

  // 1. Deep Space Base Background
  ctx.fillStyle = '#060814';
  ctx.fillRect(0, 0, w, h);

  // 2. Cyan Perspective Cyber-Grid
  ctx.strokeStyle = 'rgba(6, 182, 212, 0.12)';
  ctx.lineWidth = 1;
  for (let x = 0; x < w; x += 28) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  for (let y = 0; y < h; y += 28) {
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }

  // Twinkling Starfield Pixels
  const stars = [
    [75, 45, '#fbcfe8'], [250, 75, '#fef08a'], [380, 35, '#67e8f9'],
    [460, 90, '#ffffff'], [680, 55, '#fbcfe8'], [720, 105, '#fef08a'],
    [120, 465, '#67e8f9'], [590, 475, '#fef08a'], [890, 480, '#ffffff'],
    [940, 65, '#ec4899'], [620, 255, '#67e8f9'], [340, 195, '#ffffff'],
    [290, 430, '#fef08a'], [520, 310, '#67e8f9'], [830, 290, '#fbcfe8']
  ];
  for (let s of stars) {
    ctx.fillStyle = s[2];
    ctx.fillRect(s[0], s[1], 2, 2);
    ctx.fillStyle = 'rgba(255, 255, 255, 0.7)';
    ctx.fillRect(s[0] - 1, s[1], 4, 1);
    ctx.fillRect(s[0], s[1] - 1, 1, 4);
  }

  // 3. 45-Degree Chamfered Cyberpunk Outer Bezel & Notches
  const c = 36;
  ctx.save();
  ctx.beginPath();
  ctx.moveTo(c, 0);
  ctx.lineTo(w - c, 0);
  ctx.lineTo(w, c);
  ctx.lineTo(w, h / 2 - 28);
  ctx.arc(w, h / 2, 28, -Math.PI / 2, Math.PI / 2, true);
  ctx.lineTo(w, h - c);
  ctx.lineTo(w - c, h);
  ctx.lineTo(c, h);
  ctx.lineTo(0, h - c);
  ctx.lineTo(0, h / 2 + 28);
  ctx.arc(0, h / 2, 28, Math.PI / 2, -Math.PI / 2, true);
  ctx.lineTo(0, c);
  ctx.closePath();

  ctx.strokeStyle = '#c084fc';
  ctx.lineWidth = 5;
  ctx.shadowColor = '#d946ef';
  ctx.shadowBlur = 18;
  ctx.stroke();

  ctx.shadowBlur = 0;
  ctx.strokeStyle = '#06b6d4';
  ctx.lineWidth = 2;
  ctx.stroke();
  ctx.restore();

  drawChamferBracket(ctx, 0, 0, c, 'TL');
  drawChamferBracket(ctx, w, 0, c, 'TR');
  drawChamferBracket(ctx, 0, h, c, 'BL');
  drawChamferBracket(ctx, w, h, c, 'BR');

  drawBottomBezelAccents(ctx, w, h);

  // 4. Perforated Ticket Divider at x = 320
  const splitX = 320;
  ctx.save();
  ctx.setLineDash([8, 8]);
  ctx.strokeStyle = 'rgba(245, 158, 11, 0.65)';
  ctx.lineWidth = 2.5;
  ctx.beginPath();
  ctx.moveTo(splitX, 8);
  ctx.lineTo(splitX, h - 8);
  ctx.stroke();
  ctx.setLineDash([]);

  ctx.fillStyle = '#080c18';
  ctx.beginPath();
  ctx.arc(splitX, 2, 14, 0, Math.PI);
  ctx.fill();
  ctx.strokeStyle = '#c084fc';
  ctx.lineWidth = 2;
  ctx.stroke();

  ctx.beginPath();
  ctx.arc(splitX, h - 2, 14, Math.PI, 0);
  ctx.fill();
  ctx.stroke();
  ctx.restore();

  // 5. LEFT STUB: Security Checkpoint & 16-Bit Bouncer
  ctx.fillStyle = '#fbbf24';
  ctx.font = 'bold 12px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.shadowColor = 'rgba(251, 191, 36, 0.8)';
  ctx.shadowBlur = 8;
  ctx.fillText("★ TOKENBOUNCER ★", splitX / 2, 46);
  ctx.shadowBlur = 0;

  drawBouncerFullScene(ctx, splitX / 2, 420);

  // 6. MAIN CENTER & RIGHT SECTIONS
  const mainX = splitX + 30;

  ctx.textAlign = 'left';
  ctx.fillStyle = '#fbbf24';
  ctx.font = 'bold 15px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.shadowColor = 'rgba(251, 191, 36, 0.8)';
  ctx.shadowBlur = 10;
  ctx.fillText("★ TOKENBOUNCER ★", mainX, 48);
  ctx.shadowBlur = 0;

  draw3DArcadeTitle(ctx, mainX, 96, "★ VIP CLUB ★");
  const issuedTo = window.VIP_USER_NAME ? "ISSUED TO: " + window.VIP_USER_NAME.toUpperCase() : "ISSUED TO: VIP CLUB MEMBER";
  ctx.save();
  ctx.font = 'bold 9.5px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillStyle = '#67e8f9';
  ctx.shadowColor = 'rgba(6, 182, 212, 0.7)';
  ctx.shadowBlur = 6;
  ctx.fillText(issuedTo, mainX, 126);
  ctx.restore();
  drawArcadeHud(ctx, w - 245, 42);

  const statsStartY = 160;

  // Stat 1: LIFETIME TOKENS RESCUED
  ctx.fillStyle = '#cbd5e1';
  ctx.font = 'bold 10px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("LIFETIME TOKENS RESCUED:", mainX, statsStartY);
  draw3DStatValue(ctx, mainX, statsStartY + 38, lifetimeTokensFormatted, '#00ff88', '#064e3b', 34);

  // Stat 2: ESTIMATED SAVINGS
  ctx.fillStyle = '#cbd5e1';
  ctx.font = 'bold 10px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("ESTIMATED SAVINGS:", mainX, statsStartY + 76);
  draw3DStatValue(ctx, mainX, statsStartY + 110, usdSavedFormatted + " SAVED", '#38bdf8', '#0369a1', 28);

  // Stat 3: EST. TIME SAVED
  ctx.fillStyle = '#cbd5e1';
  ctx.font = 'bold 10px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("EST. TIME SAVED:", mainX, statsStartY + 148);
  draw3DStatValue(ctx, mainX, statsStartY + 182, estTimeSavedFormatted, '#fbbf24', '#78350f', 28);

  drawBarcodeBox(ctx, mainX, 395, 175, 65, "PC VIP 8120 PRO 2026");
  drawQrCodeBox(ctx, 755, 145, 156, 156);
  drawCommandCard(ctx, 695, 332, 265, 96);

  ctx.fillStyle = 'rgba(0, 0, 0, 0.22)';
  for (let sy = 0; sy < h; sy += 3) {
    ctx.fillRect(0, sy, w, 1);
  }
}

function drawChamferBracket(ctx, x, y, c, corner) {
  ctx.save();
  ctx.fillStyle = '#a855f7';
  ctx.strokeStyle = '#f43f5e';
  ctx.lineWidth = 2;

  ctx.beginPath();
  if (corner === 'TL') {
    ctx.moveTo(x + c, y);
    ctx.lineTo(x, y + c);
    ctx.lineTo(x + 12, y + c + 12);
    ctx.lineTo(x + c + 12, y + 12);
  } else if (corner === 'TR') {
    ctx.moveTo(x - c, y);
    ctx.lineTo(x, y + c);
    ctx.lineTo(x - 12, y + c + 12);
    ctx.lineTo(x - c - 12, y + 12);
  } else if (corner === 'BL') {
    ctx.moveTo(x + c, y);
    ctx.lineTo(x, y - c);
    ctx.lineTo(x + 12, y - c - 12);
    ctx.lineTo(x + c + 12, y - 12);
  } else if (corner === 'BR') {
    ctx.moveTo(x - c, y);
    ctx.lineTo(x, y - c);
    ctx.lineTo(x - 12, y - c - 12);
    ctx.lineTo(x - c - 12, y - 12);
  }
  ctx.closePath();
  ctx.fill();
  ctx.stroke();

  ctx.fillStyle = '#38bdf8';
  let rx = (corner.includes('R')) ? x - 18 : x + 18;
  let ry = (corner.includes('B')) ? y - 18 : y + 18;
  ctx.fillRect(rx - 2, ry - 2, 4, 4);
  ctx.restore();
}

function drawBottomBezelAccents(ctx, w, h) {
  ctx.save();
  ctx.fillStyle = '#f59e0b';
  for (let i = 0; i < 5; i++) {
    ctx.beginPath();
    ctx.moveTo(350 + i * 14, h - 8);
    ctx.lineTo(358 + i * 14, h - 18);
    ctx.lineTo(363 + i * 14, h - 18);
    ctx.lineTo(355 + i * 14, h - 8);
    ctx.closePath();
    ctx.fill();
  }
  ctx.font = 'bold 9px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.fillText("★   ★   ★", 500, h - 10);

  for (let i = 0; i < 5; i++) {
    ctx.beginPath();
    ctx.moveTo(600 + i * 14, h - 8);
    ctx.lineTo(608 + i * 14, h - 18);
    ctx.lineTo(613 + i * 14, h - 18);
    ctx.lineTo(605 + i * 14, h - 8);
    ctx.closePath();
    ctx.fill();
  }
  ctx.restore();
}

function draw3DArcadeTitle(ctx, x, y, title) {
  ctx.save();
  ctx.font = 'bold 36px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillStyle = '#3b0764';
  ctx.fillText(title, x + 4, y + 4);

  ctx.strokeStyle = '#d946ef';
  ctx.lineWidth = 5;
  ctx.strokeText(title, x, y);

  const grad = ctx.createLinearGradient(x, y - 36, x, y);
  grad.addColorStop(0, '#ffffff');
  grad.addColorStop(0.35, '#38bdf8');
  grad.addColorStop(0.7, '#8b5cf6');
  grad.addColorStop(1, '#c084fc');
  ctx.fillStyle = grad;
  ctx.shadowColor = '#06b6d4';
  ctx.shadowBlur = 12;
  ctx.fillText(title, x, y);
  ctx.restore();
}

function drawArcadeHud(ctx, x, y) {
  ctx.save();
  ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillStyle = '#ffffff';
  ctx.fillText("1UP", x, y);
  ctx.fillStyle = '#fbbf24';
  ctx.fillText("★★★★★", x + 65, y);
  ctx.fillStyle = '#94a3b8';
  ctx.fillText("*00", x + 160, y);

  ctx.fillStyle = '#ffffff';
  ctx.fillText("HIGH SCORE", x, y + 24);
  ctx.fillStyle = '#94a3b8';
  ctx.fillText("+000", x + 160, y + 24);
  ctx.fillStyle = '#fbbf24';
  ctx.fillText("★★★", x + 45, y + 44);

  ctx.fillStyle = '#ec4899';
  ctx.fillText("^", x + 195, y + 22);
  ctx.fillText("v", x + 195, y + 42);
  ctx.fillStyle = '#06b6d4';
  ctx.fillText("^", x + 205, y + 22);
  ctx.fillText("v", x + 205, y + 42);
  ctx.restore();
}

function draw3DStatValue(ctx, x, y, valStr, mainColor, shadowColor, size) {
  ctx.save();
  ctx.font = 'bold ' + size + 'px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillStyle = shadowColor;
  ctx.fillText(valStr, x + 3, y + 3);

  ctx.fillStyle = mainColor;
  ctx.shadowColor = mainColor;
  ctx.shadowBlur = 12;
  ctx.fillText(valStr, x, y);
  ctx.restore();
}

function drawBarcodeBox(ctx, x, y, w, h, codeText) {
  ctx.save();
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(x, y, w, h);
  ctx.strokeStyle = '#06b6d4';
  ctx.lineWidth = 1.5;
  ctx.strokeRect(x, y, w, h);

  ctx.fillStyle = '#090d16';
  let curX = x + 8;
  const stripes = [3, 1, 2, 4, 1, 3, 2, 1, 4, 2, 3, 1, 2, 4, 1, 3, 2, 1, 3, 4, 2, 1, 3, 2, 4, 1, 2, 3, 1, 2, 4];
  for (let s of stripes) {
    if (curX + s >= x + w - 8) break;
    ctx.fillRect(curX, y + 6, s, h - 22);
    curX += s + 2;
  }

  ctx.font = '7px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillStyle = '#090d16';
  ctx.textAlign = 'center';
  ctx.fillText(codeText, x + w / 2, y + h - 6);
  ctx.restore();
}

function drawQrCodeBox(ctx, x, y, w, h) {
  ctx.save();
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(x, y, w, h);

  ctx.strokeStyle = '#d946ef';
  ctx.lineWidth = 3.5;
  ctx.shadowColor = '#d946ef';
  ctx.shadowBlur = 14;
  ctx.strokeRect(x, y, w, h);
  ctx.shadowBlur = 0;

  try {
    const qr = window.qrcode(0, 'M');
    qr.addData("https://github.com/deemwave-dev/TokenBouncer");
    qr.make();
    const count = qr.getModuleCount();
    const pad = 10;
    const avail = w - pad * 2;
    const modSize = avail / count;
    const startX = x + pad;
    const startY = y + pad;

    ctx.fillStyle = '#090d16';
    for (let r = 0; r < count; r++) {
      for (let c = 0; c < count; c++) {
        if (qr.isDark(r, c)) {
          ctx.fillRect(
            Math.floor(startX + c * modSize),
            Math.floor(startY + r * modSize),
            Math.ceil(modSize) + (c === count - 1 ? 0 : 0.4),
            Math.ceil(modSize) + (r === count - 1 ? 0 : 0.4)
          );
        }
      }
    }
  } catch(e) {
    console.error("QR Code generation error:", e);
  }

  ctx.fillStyle = '#ffffff';
  ctx.font = 'bold 9px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.fillText("SCAN TO GET IT", x + w / 2 - 8, y + h + 18);

  drawPixelHandUp(ctx, x + w - 30, y + h + 8);
  ctx.restore();
}

function drawCommandCard(ctx, x, y, w, h) {
  ctx.save();
  ctx.fillStyle = 'rgba(6, 182, 212, 0.12)';
  ctx.fillRect(x, y, w, h);

  ctx.strokeStyle = '#06b6d4';
  ctx.lineWidth = 2.5;
  ctx.shadowColor = '#06b6d4';
  ctx.shadowBlur = 12;
  ctx.strokeRect(x, y, w, h);
  ctx.shadowBlur = 0;

  ctx.fillStyle = '#38bdf8';
  ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'left';
  ctx.fillText("🎮 RUN:", x + 12, y + 20);

  ctx.fillStyle = '#fef08a';
  ctx.font = 'bold 10px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("uvx tokenbouncer init", x + 12, y + 40);

  ctx.fillStyle = '#cbd5e1';
  ctx.font = 'bold 7.6px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("or: pip install tokenbouncer", x + 12, y + 54);

  ctx.fillStyle = '#e2e8f0';
  ctx.font = 'bold 7.5px ui-monospace, monospace';
  ctx.fillText("GET IT: github.com/deemwave-", x + 12, y + 69);
  ctx.fillText("dev/TokenBouncer", x + 12, y + 80);

  ctx.fillStyle = '#fbbf24';
  ctx.font = 'bold 8px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("▶ SCAN TO GET IT", x + 50, y + 90);

  drawPixelHandRight(ctx, x + w - 24, y + 78);
  ctx.restore();
}

function drawPixelHandUp(ctx, hx, hy) {
  ctx.save();
  ctx.fillStyle = '#ffffff';
  ctx.strokeStyle = '#020617';
  ctx.lineWidth = 1.2;

  ctx.fillRect(hx + 4, hy, 4, 12);
  ctx.strokeRect(hx + 4, hy, 4, 12);
  ctx.fillRect(hx + 8, hy + 4, 4, 10);
  ctx.strokeRect(hx + 8, hy + 4, 4, 10);
  ctx.fillRect(hx + 12, hy + 6, 4, 8);
  ctx.strokeRect(hx + 12, hy + 6, 4, 8);
  ctx.fillRect(hx, hy + 5, 4, 7);
  ctx.strokeRect(hx, hy + 5, 4, 7);
  ctx.fillRect(hx + 4, hy + 10, 12, 8);
  ctx.strokeRect(hx + 4, hy + 10, 12, 8);
  ctx.restore();
}

function drawPixelHandRight(ctx, hx, hy) {
  ctx.save();
  ctx.fillStyle = '#ffffff';
  ctx.strokeStyle = '#020617';
  ctx.lineWidth = 1.2;

  ctx.fillRect(hx + 6, hy + 4, 12, 4);
  ctx.strokeRect(hx + 6, hy + 4, 12, 4);
  ctx.fillRect(hx + 4, hy + 8, 10, 4);
  ctx.strokeRect(hx + 4, hy + 8, 10, 4);
  ctx.fillRect(hx + 4, hy + 12, 8, 4);
  ctx.strokeRect(hx + 4, hy + 12, 8, 4);
  ctx.fillRect(hx + 5, hy, 7, 4);
  ctx.strokeRect(hx + 5, hy, 7, 4);
  ctx.fillRect(hx, hy + 4, 8, 12);
  ctx.strokeRect(hx, hy + 4, 8, 12);
  ctx.restore();
}

function drawBouncerFullScene(ctx, bx, by) {
  ctx.save();

  drawSpeechPill(ctx, bx - 88, 142, 105, 34, "STATUS:", "ON THE LIST!", '#10b981', '#34d399', 'right');
  drawSpeechPill(ctx, bx + 88, 142, 105, 34, "VIP PASS:", "FOREVER PRO", '#06b6d4', '#67e8f9', 'left');

  // Draw VIP Club Background Door matching Main Screen
  const clubImg = document.getElementById('bannerClubDoor');
  if (clubImg && clubImg.complete && clubImg.naturalWidth > 0) {
    ctx.save();
    ctx.globalAlpha = 0.38;
    const cw = 230;
    const ch = 227;
    ctx.drawImage(clubImg, bx - cw / 2, by - ch - 42, cw, ch);
    ctx.restore();
  }

  // Draw Real Pixel Bouncer Sprite matching Main Banner
  const bouncerImg = document.getElementById('bannerBouncer');
  let drewBouncer = false;
  if (bouncerImg && bouncerImg.complete && bouncerImg.naturalWidth > 0) {
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    const bw = 210;
    const bh = 196;
    ctx.shadowColor = 'rgba(0, 0, 0, 0.85)';
    ctx.shadowBlur = 16;
    ctx.drawImage(bouncerImg, bx - bw / 2, by - bh - 24, bw, bh);
    ctx.restore();
    drewBouncer = true;
  } else {
    if (!window._tbBouncerLoading) {
      window._tbBouncerLoading = true;
      const preloadImg = new Image();
      preloadImg.onload = function() {
        const cvs = document.getElementById('vipTicketCanvas');
        if (cvs && typeof drawVipPassTicket === 'function') drawVipPassTicket(cvs);
      };
      preloadImg.src = window.BANNER_REST || (bouncerImg ? bouncerImg.src : '');
    }
  }

  // Velvet Rope & Chrome Stanchions in front of Bouncer
  const postLeftX = bx - 105;
  const postRightX = bx + 105;
  const postTopY = by - 140;

  drawChromePost(ctx, postLeftX, postTopY, by);
  drawChromePost(ctx, postRightX, postTopY, by);

  ctx.save();
  ctx.strokeStyle = '#dc2626';
  ctx.lineWidth = 6;
  ctx.shadowColor = '#ef4444';
  ctx.shadowBlur = 10;
  ctx.beginPath();
  ctx.moveTo(postLeftX, postTopY + 16);
  ctx.quadraticCurveTo(bx, postTopY + 70, postRightX, postTopY + 16);
  ctx.stroke();

  ctx.fillStyle = '#cbd5e1';
  ctx.fillRect(postLeftX - 3, postTopY + 12, 6, 8);
  ctx.fillRect(postRightX - 3, postTopY + 12, 6, 8);
  ctx.restore();

  drawBottomSecurityBadge(ctx, bx, by + 12);
  ctx.restore();
}

function drawSpeechPill(ctx, x, y, w, h, l1, l2, borderCol, valCol, pointerDir) {
  ctx.save();
  ctx.fillStyle = '#060a16';
  ctx.fillRect(x - w / 2, y - h / 2, w, h);

  ctx.strokeStyle = borderCol;
  ctx.lineWidth = 2;
  ctx.shadowColor = borderCol;
  ctx.shadowBlur = 8;
  ctx.strokeRect(x - w / 2, y - h / 2, w, h);

  ctx.beginPath();
  if (pointerDir === 'right') {
    ctx.moveTo(x + w / 2, y);
    ctx.lineTo(x + w / 2 + 8, y + 4);
    ctx.lineTo(x + w / 2, y + 8);
  } else {
    ctx.moveTo(x - w / 2, y);
    ctx.lineTo(x - w / 2 - 8, y + 4);
    ctx.lineTo(x - w / 2, y + 8);
  }
  ctx.fillStyle = borderCol;
  ctx.fill();

  ctx.font = 'bold 7px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.fillStyle = '#ffffff';
  ctx.fillText(l1, x, y - 4);
  ctx.fillStyle = valCol;
  ctx.fillText(l2, x, y + 8);
  ctx.restore();
}

function drawChromePost(ctx, px, topY, botY) {
  ctx.save();
  ctx.fillStyle = '#64748b';
  ctx.fillRect(px - 14, botY - 6, 28, 6);
  ctx.fillStyle = '#cbd5e1';
  ctx.fillRect(px - 10, botY - 12, 20, 6);

  const poleGrad = ctx.createLinearGradient(px - 4, 0, px + 4, 0);
  poleGrad.addColorStop(0, '#94a3b8');
  poleGrad.addColorStop(0.5, '#ffffff');
  poleGrad.addColorStop(1, '#64748b');
  ctx.fillStyle = poleGrad;
  ctx.fillRect(px - 4, topY, 8, botY - topY - 12);

  ctx.fillStyle = '#e2e8f0';
  ctx.beginPath();
  ctx.arc(px, topY - 6, 9, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(px - 4, topY - 11, 4, 4);
  ctx.restore();
}

function drawBottomSecurityBadge(ctx, bx, by) {
  ctx.save();
  const w = 180;
  const h = 34;
  ctx.fillStyle = '#100722';
  ctx.fillRect(bx - w / 2, by - h / 2, w, h);

  ctx.strokeStyle = '#c084fc';
  ctx.lineWidth = 2;
  ctx.strokeRect(bx - w / 2, by - h / 2, w, h);

  ctx.font = 'bold 7px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.fillStyle = '#fbbf24';
  ctx.fillText("SECURITY LEVEL:", bx, by - 4);

  ctx.fillStyle = '#e0e7ff';
  ctx.font = 'bold 8.5px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';
  ctx.fillText("FOREVER PRO", bx, by + 8);
  ctx.restore();
}
"""

CONTROLS_JS = r"""
const briefingText = __BRIEFING_TEXT__;
const flexCardText = __FLEX_CARD_TEXT__;
let totalLogsCount = __TOTAL_LOGS__;
const lifetimeTokensFormatted = "__LIFETIME_TOKENS_FORMATTED__";
const usdSavedFormatted = "__USD_SAVED_FORMATTED__";
const estTimeSavedFormatted = "__EST_TIME_SAVED_FORMATTED__";
const totalAdrsFormatted = "__TOTAL_ADRS_FORMATTED__";

let currentStats = {
  money: __RAW_USD_SAVED__,
  tokens: __RAW_TOKENS_SAVED__,
  efficiency: __RAW_EFFICIENCY__,
  timeSavedSeconds: __RAW_TIME_SAVED_SECONDS__,
  calls: __RAW_CALLS__,
  lastEventKey: ""
};

function formatTimeSaved(totalSeconds) {
  const secs = Math.max(0, Math.round(totalSeconds || 0));
  if (secs <= 0) return '0m';
  if (secs < 60) return secs + 's';
  if (secs < 3600) return Math.floor(secs / 60) + 'm';
  const hours = Math.floor(secs / 3600);
  const minutes = Math.floor((secs % 3600) / 60);
  return minutes > 0 ? hours + 'h ' + minutes + 'm' : hours + 'h';
}

const activeAnimations = {};

function animateNumber(elementId, startVal, endVal, duration, formatter) {
  const el = document.getElementById(elementId);
  if (!el) return;
  if (activeAnimations[elementId]) {
    cancelAnimationFrame(activeAnimations[elementId]);
    delete activeAnimations[elementId];
  }
  const startTime = performance.now();
  
  function update(now) {
    const elapsed = now - startTime;
    const progress = Math.min(elapsed / duration, 1);
    const ease = 1 - Math.pow(1 - progress, 3);
    const current = startVal + (endVal - startVal) * ease;
    el.textContent = formatter(current);
    
    if (progress < 1) {
      activeAnimations[elementId] = requestAnimationFrame(update);
    } else {
      delete activeAnimations[elementId];
      el.textContent = formatter(endVal);
      if (endVal > startVal && startVal > 0) {
        el.classList.add('kpi-pulse');
        setTimeout(() => el.classList.remove('kpi-pulse'), 800);
      }
    }
  }
  activeAnimations[elementId] = requestAnimationFrame(update);
}

// Initial Rolling Animation on Load
window.addEventListener('DOMContentLoaded', () => {
  const prevMoney = parseFloat(sessionStorage.getItem('tb_prev_money')) || 0;
  const prevTokens = parseInt(sessionStorage.getItem('tb_prev_tokens')) || 0;
  const prevEff = parseFloat(sessionStorage.getItem('tb_prev_eff')) || 0;
  const prevTimeSaved = parseFloat(sessionStorage.getItem('tb_prev_time_saved')) || 0;

  animateNumber('kpiMoney', prevMoney, currentStats.money, 1200, v => '$' + v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}));
  animateNumber('kpiTokens', prevTokens, currentStats.tokens, 1400, v => Math.round(v).toLocaleString('en-US'));
  animateNumber('kpiEfficiency', prevEff, currentStats.efficiency, 1000, v => v.toFixed(1) + '%');
  animateNumber('kpiTimeSaved', prevTimeSaved, currentStats.timeSavedSeconds, 1200, v => formatTimeSaved(v));

  sessionStorage.setItem('tb_prev_money', currentStats.money);
  sessionStorage.setItem('tb_prev_tokens', currentStats.tokens);
  sessionStorage.setItem('tb_prev_eff', currentStats.efficiency);
  sessionStorage.setItem('tb_prev_time_saved', currentStats.timeSavedSeconds);
  pollLiveStats();
});

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function classifyLiveEvent(ev) {
  const toolLower = String(ev.tool || 'interceptor').toLowerCase();
  const tokens = ev.tokens_saved || 0;
  if (toolLower.includes('gate')) {
    return { actionType: 'Gated (Reranked)', badgeClass: 'badge-purple' };
  }
  if (['decision', 'adr', 'bugfix', 'handoff', 'spec'].some(k => toolLower.includes(k))) {
    return { actionType: 'ADR Generated', badgeClass: 'badge-blue' };
  }
  if (toolLower.includes('scout')) {
    return { actionType: 'AST Compressed', badgeClass: 'badge-green' };
  }
  if (tokens > 0) {
    return { actionType: 'Blocked/Stripped', badgeClass: 'badge-red' };
  }
  return { actionType: 'Passed', badgeClass: 'badge-green' };
}

function computePeakEfficiency(data, newTokens) {
  const bytesIn = data.lifetime_bytes_in != null ? data.lifetime_bytes_in : (data.chars_in || 0);
  const bytesOut = data.lifetime_bytes_out != null ? data.lifetime_bytes_out : (data.chars_out || 0);
  let grossTokens = bytesIn / 4.0;
  if (grossTokens <= 0 && newTokens > 0) {
    grossTokens = bytesOut / 4.0 + newTokens;
  }
  if (grossTokens > 0 && newTokens > 0) {
    const eff = Math.min(100.0, Math.max(0.0, (newTokens / grossTokens) * 100.0));
    return Math.round(eff * 10) / 10;
  }
  return 0.0;
}

// Live Sync Engine (Updates live without page refresh)
window.applyLiveStats = function(data) {
  if (!data) return;
  const newTokens = data.lifetime_tokens_saved || 0;
  const newMoney = data.estimated_usd_saved || 0;
  const newCalls = data.lifetime_calls || data.calls || 0;
  const newBlockedLoops = data.blocked_loops || 0;
  const newTimeSavedSeconds = data.est_time_saved_seconds != null
    ? data.est_time_saved_seconds
    : (Math.floor((newTokens * 2) / 1000) + newBlockedLoops * 60);
  const newEff = computePeakEfficiency(data, newTokens);
  const events = Array.isArray(data.recent_events) ? data.recent_events : [];
  const firstEv = events[0] || {};
  const latestEventKey = `${firstEv.timestamp || ''}|${firstEv.tool || ''}|${firstEv.target || ''}|${events.length}`;

  if (
    newTokens !== currentStats.tokens ||
    newMoney !== currentStats.money ||
    newTimeSavedSeconds !== currentStats.timeSavedSeconds ||
    newCalls !== currentStats.calls ||
    latestEventKey !== currentStats.lastEventKey
  ) {
    animateNumber('kpiMoney', currentStats.money, newMoney, 700, v => '$' + v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}));
    animateNumber('kpiTokens', currentStats.tokens, newTokens, 800, v => Math.round(v).toLocaleString('en-US'));
    animateNumber('kpiEfficiency', currentStats.efficiency, newEff, 700, v => v.toFixed(1) + '%');
    animateNumber('kpiTimeSaved', currentStats.timeSavedSeconds, newTimeSavedSeconds, 700, v => formatTimeSaved(v));

    const kpiCallsEl = document.getElementById('kpiCalls');
    if (kpiCallsEl) kpiCallsEl.textContent = 'Across ' + newCalls.toLocaleString('en-US') + ' intercepted turns';

    const starBtn = document.querySelector('.btn-arcade-star');
    if (starBtn) starBtn.textContent = '⭐ Star on GitHub (Saved $' + newMoney.toFixed(2) + '!)';

    currentStats.money = newMoney;
    currentStats.tokens = newTokens;
    currentStats.efficiency = newEff;
    currentStats.timeSavedSeconds = newTimeSavedSeconds;
    currentStats.calls = newCalls;
    currentStats.lastEventKey = latestEventKey;

    sessionStorage.setItem('tb_prev_money', newMoney);
    sessionStorage.setItem('tb_prev_tokens', newTokens);
    sessionStorage.setItem('tb_prev_eff', newEff);
    sessionStorage.setItem('tb_prev_time_saved', newTimeSavedSeconds);

    if (events.length > 0) {
      const tbody = document.querySelector('.logs-table tbody');
      if (tbody) {
        let rowsHtml = '';
        events.forEach((ev, idx) => {
          const tokens = ev.tokens_saved || 0;
          const { actionType, badgeClass } = classifyLiveEvent(ev);
          const tokensCell = tokens > 0
            ? `<span class="token-savings-neon">+${tokens.toLocaleString('en-US')}</span>`
            : '<span class="text-muted">0</span>';
          const safeTs = escapeHtml(ev.timestamp || '');
          const safeTool = escapeHtml(ev.tool || 'interceptor');
          const safeTarget = escapeHtml(ev.target || 'action');
          const hiddenClass = idx >= 5 ? ' hidden-log-row' : '';
          const hiddenStyle = idx >= 5 && logsExpanded ? ' style="display: table-row;"' : '';
          rowsHtml += `<tr class="log-row${hiddenClass}"${hiddenStyle}>
            <td class="text-muted">${safeTs}</td>
            <td><span class="badge ${badgeClass}">${actionType}</span> <span class="tool-sublabel font-mono">(${safeTool})</span></td>
            <td class="code-target" title="${safeTarget}">${safeTarget}</td>
            <td class="text-right font-mono">${tokensCell}</td>
          </tr>`;
        });
        tbody.innerHTML = rowsHtml;
        totalLogsCount = events.length;
        const btn = document.getElementById('toggleLogsBtn');
        if (btn) {
          btn.textContent = logsExpanded
            ? 'Collapse Logs (Showing 5 of ' + totalLogsCount + ')'
            : 'Show All Logs (' + totalLogsCount + ')';
        }
      }
    }
  }
};

function pollLiveStats() {
  const oldScript = document.getElementById('tbLiveStatsScript');
  if (oldScript) oldScript.remove();
  const script = document.createElement('script');
  script.id = 'tbLiveStatsScript';
  script.src = __LIVE_STATS_SRC__ + '?_t=' + Date.now();
  document.body.appendChild(script);
}

// Continuous background polling (every 2 seconds)
setInterval(pollLiveStats, 2000);

let isSpeaking = false;
let logsExpanded = false;

window.addEventListener('keydown', function(event) {
  if (event.key === 'Escape') {
    closeVipModal();
  }
});

function openVipModal() {
  const modal = document.getElementById('vipModal');
  if (!modal) return;
  modal.classList.add('open');
  
  const canvas = document.getElementById('vipTicketCanvas');
  if (canvas) {
    drawVipPassTicket(canvas);
  }
}

function closeVipModal() {
  const modal = document.getElementById('vipModal');
  if (modal) modal.classList.remove('open');
}

function onModalBackdropClick(event) {
  if (event.target && event.target.id === 'vipModal') {
    closeVipModal();
  }
}

function downloadVipPass() {
  const canvas = document.getElementById('vipTicketCanvas');
  if (!canvas) return;
  const link = document.createElement('a');
  link.download = 'TokenBouncer_Pass.png';
  link.href = canvas.toDataURL('image/png');
  link.click();
  showArcadePopup("DOWNLOAD COMPLETE", "Pass saved as TokenBouncer_Pass.png!");
}

async function copyTicketImageOnly() {
  const canvas = document.getElementById('vipTicketCanvas');
  if (!canvas) return;

  canvas.toBlob(async function(blob) {
    if (!blob) return;
    let copiedSuccess = false;

    if (navigator.clipboard && navigator.clipboard.write && window.ClipboardItem) {
      try {
        // Write PURE PNG image to clipboard so chat/social apps paste the actual ticket image
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
        copiedSuccess = true;
      } catch (err) {
        console.warn("Clipboard image write failed:", err);
      }
    }

    if (copiedSuccess) {
      showArcadePopup("IMAGE COPIED!", "Ticket image copied! Press Ctrl+V in WhatsApp, Discord, X, or Slack!");
    } else {
      downloadVipPass();
      showArcadePopup("PASS DOWNLOADED", "Clipboard image blocked by browser. Saved as TokenBouncer_Pass.png!");
    }
  }, 'image/png');
}

function copyAndShareVipPass() {
  return copyTicketImageOnly();
}

function shareOnTwitter() {
  copyTicketImageOnly();
  const text = encodeURIComponent("🛡️ TokenBouncer saved me " + usdSavedFormatted + " (" + lifetimeTokensFormatted + " tokens / " + quotaHoursFormatted + " hrs) using local MCP context protection! Check it out:");
  const url = encodeURIComponent("https://github.com/deemwave-dev/TokenBouncer");
  const tweetUrl = "https://twitter.com/intent/tweet?text=" + text + "&url=" + url;
  window.open(tweetUrl, '_blank');
}

function showArcadePopup(title, sub) {
  let popup = document.getElementById('arcadePopup');
  if (!popup) return;
  const titleEl = document.getElementById('arcadePopupTitle');
  const subEl = document.getElementById('arcadePopupSub');
  if (titleEl) titleEl.textContent = "⚡ " + title + " ⚡";
  if (subEl) subEl.textContent = sub;

  popup.classList.add('show');
  setTimeout(() => {
    popup.classList.remove('show');
  }, 3200);
}

function fallbackCopyText(text) {
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  textarea.select();
  try {
    document.execCommand("copy");
  } catch (err) {}
  document.body.removeChild(textarea);
}

function toggleLogsTable() {
  logsExpanded = !logsExpanded;
  const hiddenRows = document.querySelectorAll('.hidden-log-row');
  hiddenRows.forEach(row => {
    row.style.display = logsExpanded ? 'table-row' : 'none';
  });
  const btn = document.getElementById('toggleLogsBtn');
  if (btn) {
    btn.textContent = logsExpanded ? 'Collapse Logs (Showing 5 of ' + totalLogsCount + ')' : 'Show All Logs (' + totalLogsCount + ')';
  }
}

function toggleSpokenBriefing() {
  if (!('speechSynthesis' in window)) {
    alert("Web Speech API is not supported in this browser.");
    return;
  }

  if (isSpeaking) {
    window.speechSynthesis.cancel();
    resetSpeakButton();
    return;
  }

  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(briefingText);
  utterance.rate = 1.05;
  utterance.pitch = 1.0;

  const voices = window.speechSynthesis.getVoices();
  const naturalVoice = voices.find(v => v.lang.startsWith("en") && (v.name.includes("Natural") || v.name.includes("Google") || v.name.includes("Siri")));
  if (naturalVoice) {
    utterance.voice = naturalVoice;
  }

  utterance.onstart = () => {
    isSpeaking = true;
    document.getElementById("btnIcon").textContent = "⏹️";
    document.getElementById("btnText").textContent = "Stop Briefing";
    document.getElementById("speakingPill").style.display = "inline-flex";
  };

  utterance.onend = () => {
    resetSpeakButton();
  };

  utterance.onerror = () => {
    resetSpeakButton();
  };

  window.speechSynthesis.speak(utterance);
}

function resetSpeakButton() {
  isSpeaking = false;
  document.getElementById("btnIcon").textContent = "🔊";
  document.getElementById("btnText").textContent = "Preview Spoken Briefing";
  document.getElementById("speakingPill").style.display = "none";
}

if ('speechSynthesis' in window) {
  window.speechSynthesis.onvoiceschanged = () => {
    window.speechSynthesis.getVoices();
  };
}
"""

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>TokenBouncer — Context ROI Dashboard</title>
  <style>
__CSS__
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="brand">
        <div class="brand-icon">🛡️</div>
        <div>
          <div class="brand-title">TokenBouncer — Context ROI Dashboard</div>
          <div class="brand-subtitle">Autonomous Context Guardrail & Architectural Asset Protector</div>
        </div>
      </div>
      <div class="header-actions">
        <!-- Arcade Share Button for Social Pass Generator -->
        <button id="flexCardBtn" class="btn-arcade-start" onclick="openVipModal()" title="Generate a downloadable PNG ROI card with your TokenBouncer savings to share or save">
          <span class="arcade-blink-pill">PNG</span>
          <span id="flexCardBtnText">📸 Get Shareable Image</span>
        </button>
        <!-- Community Feedback Button -->
        <a href="https://github.com/deemwave-dev/TokenBouncer/issues/new/choose" target="_blank" class="btn-arcade-feedback">
          💬 Give Feedback
        </a>
        <!-- Glowing Neon GitHub Star Button -->
        <a href="https://github.com/deemwave-dev/TokenBouncer" target="_blank" class="btn-arcade-star">
          ⭐ Star on GitHub (Saved __USD_SAVED__!)
        </a>
        <div class="status-pill">
          <span class="pulse-dot"></span>
          Zero-RAM Active (0 MB Daemon)
        </div>
        <div class="status-pill status-pill-sync" title="Auto-syncs metrics dynamically while you code">
          <span class="pulse-dot"></span>
          Live Sync Active (Dynamic)
        </div>
      </div>
    </header>

    <!-- Top Retro Arcade TokenBouncer VIP Club (Layered Responsive Stage) -->
    <div class="bouncer-stage-card">
      <img src="__BANNER_BG__" class="banner-bg-img" alt="Arcade Grid Floor" />
      <img id="bannerClubDoor" src="__BANNER_CLUB__" class="banner-club-door" alt="VIP Club Entrance" />
      <img id="bannerBouncer" src="__BANNER_REST__" class="banner-bouncer-sprite" alt="Bouncer" />
      <canvas id="bouncerCanvas"></canvas>
    </div>

    <!-- 3-Tier Architecture Invariant Health Banner -->
    <div class="frozen-prefix-banner">
      <div class="prefix-tier">
        <span class="tier-pill tier-locked">🔒 TIER 1: FROZEN TOP</span>
        <span class="tier-desc">AGENTS.md & Tool Schemas locked byte-for-byte in KV cache</span>
      </div>
      <div class="prefix-arrow">➜</div>
      <div class="prefix-tier">
        <span class="tier-pill tier-stable">📜 TIER 2: APPEND-ONLY HISTORY</span>
        <span class="tier-desc">Turns 1..N-1 preserve 100% warm cache prefix states</span>
      </div>
      <div class="prefix-arrow">➜</div>
      <div class="prefix-tier">
        <span class="tier-pill tier-dynamic">⚡ TIER 3: DYNAMIC BOTTOM</span>
        <span class="tier-desc">Turn N request + Tree-Sitter AST structural scout slices</span>
      </div>
    </div>

    <!-- Top KPI Grid (Streamlined 4 Shareable Cards) -->
    <div class="kpi-grid">
      <!-- 1. Estimated Dollars Saved -->
      <div class="kpi-card kpi-emerald">
        <div class="kpi-label">💰 Est. Money Saved</div>
        <div id="kpiMoney" class="kpi-value text-emerald">__USD_SAVED__</div>
        <div class="kpi-subtext">est. @ $3/1M tokens</div>
      </div>

      <!-- 2. Lifetime Tokens Rescued -->
      <div class="kpi-card kpi-blue">
        <div class="kpi-label">🛡️ Tokens Rescued</div>
        <div id="kpiTokens" class="kpi-value" style="color: #60a5fa;">__LIFETIME_TOKENS__</div>
        <div id="kpiCalls" class="kpi-subtext">Across __LIFETIME_CALLS__ intercepted turns</div>
      </div>

      <!-- 3. Peak Context Efficiency -->
      <div class="kpi-card kpi-cyan">
        <div class="kpi-label">⚡ Peak Efficiency</div>
        <div id="kpiEfficiency" class="kpi-value" style="color: #22d3ee;">__PEAK_EFFICIENCY__%</div>
        <div class="kpi-subtext">Net token reduction ratio (saved / gross)</div>
      </div>

      <!-- 4. Estimated Wall-Clock Time Saved -->
      <div class="kpi-card kpi-amber">
        <div class="kpi-label">⏱️ Est. Time Saved</div>
        <div id="kpiTimeSaved" class="kpi-value" style="color: #fbbf24;">__EST_TIME_SAVED__</div>
        <div class="kpi-subtext">est. wall-clock time (~2s/1k deduped tokens + ~1m/blocked loop)</div>
      </div>
    </div>

    <!-- Recent Interceptions Table -->
    <div class="section-title">⚡ Recent Bouncer Interceptions</div>
    <div class="panel">
      <table class="logs-table">
        <thead>
          <tr>
            <th style="width: 170px;">Timestamp</th>
            <th style="width: 200px;">Action Type</th>
            <th>Target Command / Source File</th>
            <th style="width: 140px; text-align: right;">Tokens Saved</th>
          </tr>
        </thead>
        <tbody>
__RECENT_ROWS__
        </tbody>
      </table>
__TOGGLE_BTN__
    </div>

__ADR_SECTION__

    <!-- TokenBouncer Context Guardrail Hero Card -->
    <div class="hero-card">
      <div class="hero-content">
        <div class="hero-tag">🛡️ TOKENBOUNCER — CONTEXT PROTECTION SUITE</div>
        <h2 class="hero-title">Local Context Compression & Architecture Guardrails</h2>
        <p class="hero-text">
          TokenBouncer protects your token quota and prevents runaway test-loop spend:
        </p>

        <!-- 3 Feature Grid -->
        <div class="desktop-features-grid">
          <div class="desktop-feature-item">
            <div class="feature-icon">⚡</div>
            <div class="feature-body">
              <div class="feature-heading">Lossless CCR</div>
              <div class="feature-desc">Prunes noisy build/test logs to exit status and assertions while keeping full logs in a 50-file cache.</div>
            </div>
          </div>
          <div class="desktop-feature-item">
            <div class="feature-icon">🛡️</div>
            <div class="feature-body">
              <div class="feature-heading">Velocity Circuit Breaker</div>
              <div class="feature-desc">Halts execution after 3 identical repeating error signatures, stopping infinite retry spend.</div>
            </div>
          </div>
          <div class="desktop-feature-item">
            <div class="feature-icon">🔒</div>
            <div class="feature-body">
              <div class="feature-heading">100% Local & Private</div>
              <div class="feature-desc">Runs entirely on your machine via MCP stdio. Zero third-party telemetry, zero external tracking.</div>
            </div>
          </div>
        </div>

__HERO_BRIEFING_SECTION__
      </div>
    </div>

    <!-- Supercharged Full-Width GitHub Star CTA Card -->
    <footer class="star-cta-card">
      <div class="star-cta-left">
        <div class="star-cta-badge">⭐ OPEN SOURCE & COMMUNITY BACKED</div>
        <div class="star-cta-title">Saved you API quota today? Back the project with a GitHub Star ⭐</div>
        <div class="star-cta-sub">__STAR_CTA_SUB__</div>
      </div>
      <div class="star-cta-right">
        <a href="https://github.com/deemwave-dev/TokenBouncer" target="_blank" class="btn-github-star-lg">
          <svg class="github-svg-icon" viewBox="0 0 24 24" width="22" height="22" fill="currentColor">
            <path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z"/>
          </svg>
          <span>Star on GitHub</span>
          <span class="star-badge-counter">⭐ FREE</span>
        </a>
      </div>
    </footer>
  </div>

  <!-- Retro Pixel VIP Entry Pass Modal Overlay -->
  <div id="vipModal" class="vip-modal-backdrop" onclick="onModalBackdropClick(event)">
    <div class="vip-modal-container">
      <div class="vip-modal-header">
        <div class="vip-modal-title">🛡️ SHARE TOKENBOUNCER PASS</div>
        <button class="vip-modal-close" onclick="closeVipModal()" title="Close">✕</button>
      </div>
      <div class="vip-modal-body">
        <div class="ticket-canvas-wrap">
          <canvas id="vipTicketCanvas" width="1000" height="500"></canvas>
          <!-- Arcade Pop-up Notification Animation -->
          <div id="arcadePopup" class="arcade-popup-toast">
            <div class="arcade-popup-stars">★★★★★</div>
            <div id="arcadePopupTitle" class="arcade-popup-title">⚡ IMAGE COPIED! ⚡</div>
            <div id="arcadePopupSub" class="arcade-popup-sub">Ticket image is on your clipboard!</div>
            <div class="arcade-popup-hint">Press Ctrl+V in Discord, WhatsApp, X, or Slack to paste the image directly!</div>
          </div>
        </div>
      </div>
      <div class="vip-modal-footer">
        <button id="btnDownloadPass" class="btn-arcade-action btn-arcade-download" onclick="downloadVipPass()">
          📥 Download Pass (.png)
        </button>
        <button id="btnCopyImagePass" class="btn-arcade-action btn-arcade-share" onclick="copyTicketImageOnly()">
          📋 Copy Ticket Image
        </button>
        <button id="btnShareX" class="btn-arcade-action btn-arcade-twitter" onclick="shareOnTwitter()">
          🐦 Post to X / Twitter
        </button>
      </div>
    </div>
  </div>

  <script>
    window.BANNER_BG = "__BANNER_BG__";
    window.BANNER_CLUB = "__BANNER_CLUB__";
    window.BANNER_REST = "__BANNER_REST__";
    window.BANNER_STOP = "__BANNER_STOP__";
    window.BANNER_GO = "__BANNER_GO__";
__CANVAS_JS__
__TICKET_JS__
__CONTROLS_JS__
  </script>
</body>
</html>
"""

def update_dashboard(output_dir: Optional[Path] = None) -> str:
    """Renders Dashboard.html and updates briefing queue."""
    tokenbouncer_dir = get_tokenbouncer_dir()
    project_root = get_project_root()
    stats_path = tokenbouncer_dir / "stats.json"
    queue_path = tokenbouncer_dir / "concierge_briefing_queue.json"
    if output_dir is not None:
        out_root = Path(output_dir).expanduser().resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        dashboard_path = out_root / "Dashboard.html"
    else:
        dashboard_path = project_root / "Dashboard.html"

    # 1. Load Stats (prefer global cross-project stats when available)
    global_dir = _global_stats_dir()
    active_stats_path = stats_path
    live_stats_src = ".tokenbouncer/live_stats.js"
    if global_dir is not None:
        global_stats_path = global_dir / "global_stats.json"
        if global_stats_path.exists():
            active_stats_path = global_stats_path
        live_stats_src = (global_dir / "global_live_stats.js").as_uri()

    stats = {}
    if active_stats_path.exists():
        try:
            with open(active_stats_path, "r", encoding="utf-8") as f:
                stats = json.load(f)
        except Exception as exc:
            logger.warning("Failed to load stats from %s: %s", active_stats_path, exc)

    lifetime_tokens = stats.get("lifetime_tokens_saved", 0)
    usd_saved = stats.get("estimated_usd_saved", round(lifetime_tokens * (3.00 / 1_000_000), 2))
    lifetime_calls = stats.get("lifetime_calls", stats.get("calls", 0))
    blocked_loops = int(stats.get("blocked_loops", 0))
    est_time_saved_seconds = int(
        stats.get(
            "est_time_saved_seconds",
            calculate_est_time_saved_seconds(lifetime_tokens, blocked_loops),
        )
    )
    est_time_saved_formatted = format_time_saved(est_time_saved_seconds)
    recent_events = stats.get("recent_events", [])

    # 2. Discover ADRs (only when Obsidian is enabled and vault exists on disk)
    vault_dir = get_vault_path() if is_obsidian_enabled() else None
    obsidian_active = vault_dir is not None and vault_dir.exists()
    if obsidian_active:
        adrs = _scan_adrs(vault_dir)
        total_adrs = len(adrs)

        # 3. Create Spoken Executive Briefing
        spoken_summary = _generate_spoken_briefing(adrs)
        briefing_queue = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "vault_path": str(vault_dir),
            "total_adrs_queued": total_adrs,
            "spoken_summary": spoken_summary,
            "latest_adrs": [
                {"title": a["title"], "project": a["project"], "date": a["date"]}
                for a in adrs[:5]
            ]
        }

        try:
            queue_path.parent.mkdir(parents=True, exist_ok=True)
            with open(queue_path, "w", encoding="utf-8") as f:
                json.dump(briefing_queue, f, indent=2)
        except Exception as exc:
            logger.warning("Failed to write briefing queue %s: %s", queue_path, exc)
    else:
        adrs = []
        total_adrs = 0
        spoken_summary = ""

    # 4. Generate HTML Table Rows
    if obsidian_active:
        flex_card_text = (
            f"🛡️ TokenBouncer saved me ~${usd_saved:,.2f} est. ({lifetime_tokens:,} tokens, "
            f"~{est_time_saved_formatted} est. time saved) and auto-logged {total_adrs} architecture decisions. "
            "Zero-RAM local MCP."
        )
    else:
        flex_card_text = (
            f"🛡️ TokenBouncer saved me ~${usd_saved:,.2f} est. ({lifetime_tokens:,} tokens, "
            f"~{est_time_saved_formatted} est. time saved). Zero-RAM local MCP."
        )
    js_flex_card_text = json.dumps(flex_card_text)
    js_spoken_summary = json.dumps(spoken_summary)

    recent_rows_html = ""
    total_logs = len(recent_events)
    if recent_events:
        for idx, ev in enumerate(recent_events):
            tool = ev.get("tool", "interceptor")
            target = ev.get("target", "action")
            tokens = ev.get("tokens_saved", 0)
            ts = ev.get("timestamp", "")
            
            tool_lower = str(tool).lower()
            target_lower = str(target).lower()

            # Color-coded badges
            if "gate" in tool_lower:
                action_type = "Gated (Reranked)"
                badge_class = "badge-purple"
            elif any(k in tool_lower for k in ["decision", "adr", "bugfix", "handoff", "spec"]):
                action_type = "ADR Generated"
                badge_class = "badge-blue"
            elif "scout" in tool_lower:
                action_type = "AST Compressed"
                badge_class = "badge-green"
            elif tokens > 0:
                action_type = "Blocked/Stripped"
                badge_class = "badge-red"
            else:
                action_type = "Passed"
                badge_class = "badge-green"

            if tokens > 0:
                tokens_cell = f'<span class="token-savings-neon">+{tokens:,}</span>'
            else:
                tokens_cell = '<span class="text-muted">0</span>'

            # Sanitize target to protect clean-room CI scan & prevent path leaks
            safe_target = sanitize_log_text(str(target))
            safe_target = re.sub(r'[A-Za-z]:[/\\][^\s"\'<>]*', '[local_path]', safe_target)
            safe_target_escaped = safe_target.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')

            # Collapsible: Default only first 5 visible
            row_hidden_class = " hidden-log-row" if idx >= 5 else ""

            recent_rows_html += f"""          <tr class="log-row{row_hidden_class}">
            <td class="text-muted">{ts}</td>
            <td><span class="badge {badge_class}">{action_type}</span> <span class="tool-sublabel font-mono">({tool})</span></td>
            <td class="code-target" title="{safe_target_escaped}">{safe_target_escaped}</td>
            <td class="text-right font-mono">{tokens_cell}</td>
          </tr>\n"""
    else:
        recent_rows_html = """          <tr>
            <td colspan="4" class="text-center text-muted" style="padding: 2rem;">
              No recent interceptions recorded yet. Run tests or scout files via TokenBouncer to see live receipts!
            </td>
          </tr>\n"""

    if total_logs > 5:
        toggle_button_html = f"""      <div class="table-toggle-bar">
        <button id="toggleLogsBtn" class="btn-toggle-logs" onclick="toggleLogsTable()">
          Show All Logs ({total_logs})
        </button>
      </div>"""
    else:
        toggle_button_html = ""

    adr_cards_html = ""
    if adrs:
        for a in adrs[:6]:
            clean_snippet = re.sub(r'[*_#`]', '', a["snippet"])
            adr_cards_html += f"""        <div class="adr-card">
          <div class="adr-meta">
            <span class="badge badge-purple">{a['project']}</span>
            <span class="text-muted text-sm">{a['date']}</span>
          </div>
          <h4 class="adr-title">{a['title']}</h4>
          <span class="adr-file-tag font-mono" title="{a['filename']}">[[{a['filename']}]]</span>
          <p class="adr-snippet">{clean_snippet[:160]}...</p>
        </div>\n"""
    elif vault_dir is not None and vault_dir.exists():
        adr_cards_html = f"""        <div class="adr-card text-center" style="grid-column: 1 / -1; padding: 2rem;">
          <p class="text-muted">No ADR files found in vault: <code>{vault_dir}</code></p>
          <p class="text-sm text-muted">Invoke <code>bouncer_log_decision</code> to document your first architectural milestone.</p>
        </div>\n"""
    else:
        adr_cards_html = """        <div class="adr-card text-center" style="grid-column: 1 / -1; padding: 2rem;">
          <p class="text-muted">Obsidian ADR integration is disabled or no vault is configured.</p>
          <p class="text-sm text-muted">Configure an Obsidian vault in <code>.tokenbouncer/config.json</code> to enable ADR timeline tracking.</p>
        </div>\n"""

    # Calculate honest net savings ratio (saved / gross)
    lifetime_bytes_in = stats.get("lifetime_bytes_in")
    lifetime_bytes_out = stats.get("lifetime_bytes_out")
    chars_in = stats.get("chars_in", 0)
    chars_out = stats.get("chars_out", 0)
    gross_tokens = (lifetime_bytes_in if lifetime_bytes_in is not None else chars_in) / 4.0
    if gross_tokens <= 0 and lifetime_tokens > 0:
        out_val = lifetime_bytes_out if lifetime_bytes_out is not None else chars_out
        gross_tokens = out_val / 4.0 + lifetime_tokens
    if gross_tokens > 0 and lifetime_tokens > 0:
        peak_efficiency = round(min(100.0, max(0.0, (lifetime_tokens / gross_tokens) * 100.0)), 1)
    else:
        peak_efficiency = 0.0

    vault_name = vault_dir.name if obsidian_active else "Disabled"
    if obsidian_active:
        adr_section_html = f"""    <!-- Second Brain ADR Timeline -->
    <div class="section-title">🧠 Second Brain ADR Timeline (<code>{vault_name}</code>)</div>
    <div class="panel">
      <div class="adr-grid">
{adr_cards_html}      </div>
    </div>"""
        hero_briefing_section_html = f"""        <div class="hero-actions">
          <button id="speakBtn" class="btn-primary" onclick="toggleSpokenBriefing()">
            <span id="btnIcon">🔊</span>
            <span id="btnText">Preview Audio Briefing</span>
          </button>
          <div id="speakingPill" class="speaking-indicator">
            <span class="pulse-dot"></span> Synthesizing native voice...
          </div>
        </div>

        <div id="speechTextDisplay" class="speech-box">
          "{spoken_summary}"
        </div>"""
        star_cta_sub = (
            "TokenBouncer keeps your LLM coding sessions lean, saves context window limits, "
            "and auto-documents architecture with zero background RAM."
        )
    else:
        adr_section_html = ""
        hero_briefing_section_html = ""
        star_cta_sub = (
            "TokenBouncer keeps your LLM coding sessions lean and saves context window limits "
            "with zero background RAM."
        )

    # Populate controls JS with dynamic statistics
    controls_js_filled = CONTROLS_JS.replace("__BRIEFING_TEXT__", js_spoken_summary)\
                                    .replace("__FLEX_CARD_TEXT__", js_flex_card_text)\
                                    .replace("__TOTAL_LOGS__", str(total_logs))\
                                    .replace("__LIFETIME_TOKENS_FORMATTED__", f"{lifetime_tokens:,}")\
                                    .replace("__USD_SAVED_FORMATTED__", f"${usd_saved:,.2f}")\
                                    .replace("__EST_TIME_SAVED_FORMATTED__", est_time_saved_formatted)\
                                    .replace("__RAW_USD_SAVED__", str(usd_saved))\
                                    .replace("__RAW_TOKENS_SAVED__", str(lifetime_tokens))\
                                    .replace("__RAW_EFFICIENCY__", str(peak_efficiency))\
                                    .replace("__RAW_TIME_SAVED_SECONDS__", str(est_time_saved_seconds))\
                                    .replace("__RAW_CALLS__", str(lifetime_calls))\
                                    .replace("__TOTAL_ADRS_FORMATTED__", str(total_adrs))\
                                    .replace("__LIVE_STATS_SRC__", json.dumps(live_stats_src))

    canvas_js_filled = CANVAS_ANIMATION_JS.replace("__RAW_TOKENS__", str(lifetime_tokens))\
                                          .replace("__RAW_CALLS__", str(lifetime_calls))

    # Assemble HTML
    bg_data, club_data, rest_data, stop_data, go_data = _get_banner_assets()
    html = HTML_TEMPLATE.replace("__CSS__", DASHBOARD_CSS)\
                         .replace("__BANNER_BG__", bg_data)\
                         .replace("__BANNER_CLUB__", club_data)\
                         .replace("__BANNER_REST__", rest_data)\
                         .replace("__BANNER_STOP__", stop_data)\
                         .replace("__BANNER_GO__", go_data)\
                         .replace("__CANVAS_JS__", canvas_js_filled)\
                         .replace("__TICKET_JS__", TICKET_GENERATOR_JS)\
                         .replace("__CONTROLS_JS__", controls_js_filled)\
                         .replace("__PEAK_EFFICIENCY__", f"{peak_efficiency:.1f}")\
                         .replace("__LIFETIME_TOKENS__", f"{lifetime_tokens:,}")\
                         .replace("__LIFETIME_CALLS__", f"{lifetime_calls:,}")\
                         .replace("__USD_SAVED__", f"${usd_saved:,.2f}")\
                         .replace("__EST_TIME_SAVED__", est_time_saved_formatted)\
                         .replace("__TOTAL_ADRS__", str(total_adrs))\
                         .replace("__RECENT_ROWS__", recent_rows_html)\
                         .replace("__TOGGLE_BTN__", toggle_button_html)\
                         .replace("__ADR_SECTION__", adr_section_html)\
                         .replace("__HERO_BRIEFING_SECTION__", hero_briefing_section_html)\
                         .replace("__STAR_CTA_SUB__", star_cta_sub)

    try:
        with open(dashboard_path, "w", encoding="utf-8") as f:
            f.write(html)
        return str(dashboard_path)
    except Exception as e:
        return f"Error writing dashboard: {str(e)}"

if __name__ == "__main__":
    out = update_dashboard()
    print(f"✅ Dashboard generated at: {out}")
