"""
TokenBouncer — Vault Recall & Graph Engine (vault_recall.py)
===========================================================
Provides fast contextual retrieval over ADRs and vault Markdown notes using:
1. Regex [[wikilink]] graph topology and backlink parsing.
2. God-Node downweighting (>10 links) to prevent context flooding.
3. Fast lexical matching + optional nomic-embed-text semantic ranking.
Returns a ~200-token compact architectural context card.
"""

import os
import re
import json
from pathlib import Path
from typing import Dict, List, Set, Tuple, Optional
from tokenbouncer.meter import GLOBAL_METER
from tokenbouncer.config import get_logger, get_vault_path, is_obsidian_enabled

logger = get_logger(__name__)

OLLAMA_EMBED_URL = "http://localhost:11434/api/embeddings"
OLLAMA_EMBED_MODEL = "nomic-embed-text"

class VaultRecallEngine:
    """Zero-overhead graph parser and searcher."""

    GOD_NODE_THRESHOLD = 10

    def recall(self, query: str, vault_dir: Optional[str] = None) -> str:
        if vault_dir is None:
            if not is_obsidian_enabled():
                return (
                    "ℹ️ [TokenBouncer Recall]: Obsidian vault recall is disabled by default (opt-in). "
                    'Enable `"obsidian_enabled": true` in `~/.tokenbouncer/config.json` or `.tokenbouncer/config.json` '
                    "(or set `TOKENBOUNCER_OBSIDIAN_ENABLED=1` / pass `vault_dir`) to query notes."
                )
            resolved_vault = get_vault_path()
            if not resolved_vault:
                return "ℹ️ [TokenBouncer Recall]: No Obsidian vault path configured."
            target_dir = os.path.abspath(str(resolved_vault))
        else:
            target_dir = os.path.abspath(str(vault_dir))

        if not os.path.isdir(target_dir):
            return f"ℹ️ [TokenBouncer Recall]: Vault directory not found: {target_dir}. No past ADRs exist yet."

        md_files = []
        for root, dirs, files in os.walk(target_dir):
            # Skip hidden and trash directories (sort for deterministic traversal)
            dirs[:] = sorted([d for d in dirs if not d.startswith(".") and d != ".trash"])
            for f in sorted(files):
                if f.endswith(".md"):
                    md_files.append(os.path.join(root, f))

        md_files.sort()

        if not md_files:
            return f"ℹ️ [TokenBouncer Recall]: No decision records or notes found in {target_dir}."

        # Parse nodes and backlinks
        graph, node_titles = self._build_local_graph(md_files)
        
        # Match query keywords against notes
        query_terms = [t.lower() for t in re.findall(r'\w+', query) if len(t) > 2]
        scored_nodes = []

        for fpath in md_files:
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                score = sum(content.lower().count(term) for term in query_terms)
                
                # Check for in-links
                fname = os.path.basename(fpath)
                in_degree = len(graph.get(fname, set()))
                if in_degree > self.GOD_NODE_THRESHOLD:
                    score = score * 0.5  # Downweight God Node
                
                if score > 0:
                    # Extract title
                    title_match = re.search(r'(?:title|about):\s*"(.*?)"', content)
                    if not title_match:
                        title_match = re.search(r'(?:title|about):\s*(.+)$', content, re.MULTILINE)
                    if not title_match:
                        title_match = re.search(r'^#+\s+(.+)$', content, re.MULTILINE)
                    title = title_match.group(1).strip() if title_match else fname

                    # Detect note type (frontmatter or prefix)
                    type_match = re.search(r'type:\s*([a-zA-Z0-9_\-]+)', content)
                    if type_match:
                        note_type = type_match.group(1).strip().upper()
                    elif fname.startswith("BUG_"): note_type = "BUGFIX"
                    elif fname.startswith("HANDOFF_"): note_type = "HANDOFF"
                    elif fname.startswith("SPEC_"): note_type = "SPEC"
                    elif fname.startswith("ADR_"): note_type = "ADR"
                    else: note_type = "NOTE"

                    # Boost score if query terms match title, filename, or note type
                    title_blob = f"{fname} {title}".lower()
                    score += sum(8 for term in query_terms if term in title_blob)
                    if note_type.lower() in query.lower():
                        score += 15

                    # Priority 1: Extract 🔊 Audio Brief
                    audio_match = re.search(r'#{1,3}\s*(?:🔊\s*)?Audio Brief\s*\n(.*?)(?=\n#{1,3}|\Z)', content, re.DOTALL | re.IGNORECASE)
                    
                    # Priority 2: Extract specific action section
                    section_match = re.search(r'#{1,3}\s*(?:Decision|The Fix|Immediate Next Step|Purpose|Completed This Session)\s*\n(.*?)(?=\n#{1,3}|\Z)', content, re.DOTALL | re.IGNORECASE)

                    if audio_match:
                        snippet = audio_match.group(1).strip()[:180]
                    elif section_match:
                        snippet = section_match.group(1).strip()[:180]
                    else:
                        body = re.sub(r'^---.*?---\s*', '', content, flags=re.DOTALL)
                        body = re.sub(r'#+\s+.*?\n', '', body).strip()
                        snippet = body[:180].strip().replace('\n', ' ') if body else content[:120].strip()

                    scored_nodes.append((score, title, fname, snippet, len(content), note_type))
            except Exception as exc:
                logger.warning("Failed to index vault note %s: %s", fname, exc)
                continue

        scored_nodes.sort(key=lambda x: x[0], reverse=True)
        top_matches = scored_nodes[:3]

        if not top_matches:
            # Fall back to latest notes
            return f"ℹ️ [TokenBouncer Recall]: No matching architectural decisions or notes found for query: '{query}'."

        # Build compact context card (<200 tokens)
        card_lines = [
            f"🧠 [TokenBouncer Context Card: {len(top_matches)} Relevant Decision(s)/Note(s)]"
        ]
        top_matched_chars = 0
        for score, title, fname, snippet, file_chars, n_type in top_matches:
            top_matched_chars += file_chars
            card_lines.append(f"• [[{fname}]] [{n_type}]: {title}")
            card_lines.append(f"  Brief: {snippet}")

        result = "\n".join(card_lines)
        chars_out = len(result)
        
        meter_stat = GLOBAL_METER.record(top_matched_chars, chars_out, tool="bouncer_recall", target=query)
        return f"{result}\n\n{meter_stat['receipt']}"

    def _build_local_graph(self, md_files: List[str]) -> Tuple[Dict[str, Set[str]], Dict[str, str]]:
        """Parses [[wikilinks]] across files."""
        graph: Dict[str, Set[str]] = {}
        node_titles: Dict[str, str] = {}
        link_pattern = re.compile(r'\[\[(.*?)\]\]')

        for fpath in md_files:
            fname = os.path.basename(fpath)
            graph[fname] = set()
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                links = link_pattern.findall(content)
                for l in links:
                    target = l.strip()
                    if not target.endswith(".md"):
                        target += ".md"
                    graph.setdefault(target, set()).add(fname)
            except Exception as exc:
                logger.debug("Failed to parse wikilinks from %s: %s", fpath, exc)

        return graph, node_titles

GLOBAL_RECALL = VaultRecallEngine()

def recall_vault(query: str, vault_dir: Optional[str] = None) -> str:
    """Wrapper function for tool invocation."""
    return GLOBAL_RECALL.recall(query, vault_dir=vault_dir)
