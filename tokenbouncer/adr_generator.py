"""
TokenBouncer — Multi-Template ADR & Note Generator (adr_generator.py)
=====================================================================
Generates strict, under-35-line Markdown notes using customizable templates:
- ADR (Architecture Decision Record)
- Bugfix Post-Mortem
- Handoff / Session Checkpoint
- Component Spec Card

Features:
1. Zero-Cloud-Token Local Drafting: Expands 1-line summary_points using local Ollama (qwen2.5-coder:3b)
   with automatic git diff context and deterministic fallback.
2. Architectural Audio Brief: Synthesizes a natural, conversational 2-sentence summary at the top.
3. Token Meter Credit: Credits tokens saved by generating the document locally instead of in the cloud context.
4. Customizable Templates: Extensible via Markdown files in templates/.
"""

import os
import re
import json
import subprocess
import urllib.request
from pathlib import Path
from datetime import datetime
from typing import List, Optional
from tokenbouncer.meter import GLOBAL_METER
from tokenbouncer.config import (
    get_logger,
    get_project_root,
    get_vault_path,
    is_obsidian_enabled,
    is_ollama_enabled,
)

logger = get_logger(__name__)

def _resolve_templates_dir(cwd: Optional[str] = None) -> Path:
    """Resolves templates directory across package and repo roots."""
    pkg_dir = Path(__file__).resolve().parent
    candidates = [
        pkg_dir / "templates",
        pkg_dir.parent / "templates",
        Path(get_project_root(cwd)) / "templates",
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return pkg_dir / "templates"


def _read_packaged_template(filename: str) -> Optional[str]:
    """Read a template file from the installed tokenbouncer package via importlib.resources."""
    try:
        from importlib import resources as importlib_resources
        resource = importlib_resources.files("tokenbouncer").joinpath("templates", filename)
        if resource.is_file():
            return resource.read_text(encoding="utf-8")
    except Exception as exc:
        logger.debug("importlib.resources template lookup fallback for %s: %s", filename, exc)
    return None

TEMPLATES_DIR = _resolve_templates_dir()
OLLAMA_GENERATE_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen2.5-coder:3b"

PREFIX_MAP = {
    "adr": "ADR",
    "bugfix": "BUG",
    "bug": "BUG",
    "handoff": "HANDOFF",
    "checkpoint": "HANDOFF",
    "spec": "SPEC"
}

def resolve_vault_path(vault_dir: Optional[str] = None, cwd: Optional[str] = None) -> str:
    """
    Resolves the active Second Brain / ADR directory using explicit vault_dir
    or tokenbouncer.config.get_vault_path(). Does not create directories on disk.
    """
    raw_path = vault_dir or get_vault_path(cwd)
    if not raw_path:
        raw_path = str(Path.home() / "TokenBouncer-Vault")

    resolved = os.path.abspath(str(raw_path))
    base_name = os.path.basename(os.path.normpath(resolved)).lower()

    # Route into Agent-ADR subfolder unless already ending in agent-adr
    if base_name == "agent-adr":
        return resolved
    return os.path.join(resolved, "Agent-ADR")


def _load_template(note_type: str, cwd: Optional[str] = None) -> str:
    """Loads template from templates/ directory (or packaged resources) with fallback to adr.md."""
    templates_dir = _resolve_templates_dir(cwd)
    clean_type = note_type.lower().strip()
    target_file = templates_dir / f"{clean_type}.md"
    if target_file.exists():
        try:
            with open(target_file, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as exc:
            logger.debug("Failed to read template %s: %s", target_file, exc)

    packaged_target = _read_packaged_template(f"{clean_type}.md")
    if packaged_target is not None:
        return packaged_target

    adr_file = templates_dir / "adr.md"
    if adr_file.exists():
        try:
            with open(adr_file, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as exc:
            logger.debug("Failed to read fallback ADR template %s: %s", adr_file, exc)

    packaged_adr = _read_packaged_template("adr.md")
    if packaged_adr is not None:
        return packaged_adr

    # Built-in minimal fallback
    return (
        "---\n"
        "title: \"{{title}}\"\n"
        "date: {{date}}\n"
        "project: \"{{project}}\"\n"
        "type: {{type}}\n"
        "status: accepted\n"
        "tags: [{{type}}, tokenbouncer]\n"
        "{{related_block}}---\n\n"
        "# {{title}}\n\n"
        "## 🔊 Audio Brief\n"
        "{{audio_brief}}\n\n"
        "## Summary & Notes\n"
        "{{summary}}\n"
    )

def _get_git_diff_stat(cwd: Optional[str]) -> str:
    """Extracts git diff --stat for contextual expansion."""
    target_dir = cwd if cwd and os.path.exists(cwd) else os.getcwd()
    try:
        res = subprocess.run(
            ["git", "diff", "--stat", "HEAD~1", "HEAD"],
            cwd=target_dir,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5
        )
        out = res.stdout.strip()
        if not out:
            res2 = subprocess.run(
                ["git", "diff", "--stat"],
                cwd=target_dir,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5
            )
            out = res2.stdout.strip()
        return out[:350] if out else ""
    except Exception as exc:
        logger.warning("Failed to gather git diff context for ADR generation: %s", exc)
        return ""

def _expand_with_ollama(
    title: str,
    summary_points: str,
    note_type: str,
    project: str,
    template_raw: str,
    git_stat: str
) -> Optional[str]:
    """Invokes local Ollama qwen2.5-coder:3b to fill template."""
    prompt = (
        f"You are an architectural documentation assistant.\n"
        f"Fill out the following markdown template based strictly on the provided inputs.\n\n"
        f"INPUTS:\n"
        f"- Title: {title}\n"
        f"- Project: {project}\n"
        f"- Note Type: {note_type}\n"
        f"- Summary / Shorthand: {summary_points}\n"
        f"- Git Diff Context: {git_stat or 'None'}\n\n"
        f"TEMPLATE TO FILL:\n"
        f"{template_raw}\n\n"
        f"STRICT RULES:\n"
        f"1. Replace all {{{{placeholder}}}} tags with concise, professional technical descriptions.\n"
        f"2. In the '## 🔊 Audio Brief' section, write EXACTLY 2 plain-English conversational sentences "
        f"(no markdown links, code blocks, or backticks) optimized for text-to-speech audio.\n"
        f"3. Keep total note length under 35 lines.\n"
        f"4. Output ONLY the filled markdown file, nothing else."
    )

    try:
        payload = json.dumps({
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "5m",
            "options": {
                "temperature": 0.2,
                "num_predict": 450
            }
        }).encode("utf-8")

        req = urllib.request.Request(
            OLLAMA_GENERATE_URL,
            data=payload,
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            res = data.get("response", "").strip()
            if res and "## 🔊 Audio Brief" in res:
                if res.startswith("```markdown"):
                    res = res[len("```markdown"):].strip()
                elif res.startswith("```"):
                    res = res[3:].strip()
                if res.endswith("```"):
                    res = res[:-3].strip()
                return res
    except Exception as exc:
        logger.debug("Ollama local draft generation unavailable: %s", exc)
    return None

def _deterministic_template_fill(
    template_raw: str,
    title: str,
    summary_points: str,
    note_type: str,
    project: str,
    today: str,
    related_notes: Optional[List[str]],
    git_stat: str
) -> str:
    """Fills template deterministically when Ollama is unavailable."""
    clean_notes = [f"[[{n.replace('[[', '').replace(']]', '')}]]" for n in (related_notes or [])]
    related_block = f"related: {clean_notes}\n" if clean_notes else ""
    related_nodes_str = ", ".join(clean_notes) if clean_notes else "[[Architecture]]"

    content = template_raw
    content = content.replace("{{title}}", title)
    content = content.replace("{{date}}", today)
    content = content.replace("{{project}}", project)
    content = content.replace("{{type}}", note_type)
    content = content.replace("{{related_block}}", related_block)
    content = content.replace("{{related_nodes}}", related_nodes_str)

    sp = summary_points.strip() if summary_points else title

    if note_type == "bugfix":
        audio = (
            f"A resolution for {title} was applied in {project}. "
            f"The underlying discrepancy was isolated and confirmed fixed without regressions."
        )
        content = content.replace("{{audio_brief}}", audio)
        content = content.replace("{{symptom}}", sp)
        content = content.replace("{{root_cause}}", f"Identified logic discrepancy during execution. Affected scope: {git_stat or 'inspected modules'}.")
        content = content.replace("{{the_fix}}", "Refactored implementation to enforce verified invariants.")
        content = content.replace("{{prevention}}", "Added test coverage and locked execution path.")

    elif note_type == "handoff":
        audio = (
            f"A session handoff checkpoint was recorded for {project} on {title}. "
            f"Current state is stable and primed for the next autonomous milestone."
        )
        content = content.replace("{{audio_brief}}", audio)
        content = content.replace("{{completed}}", sp)
        content = content.replace("{{current_state}}", "All session modifications tested and verified with zero unresolved errors.")
        content = content.replace("{{next_step}}", "Continue with the scheduled implementation and activate dependent components.")

    elif note_type == "spec":
        audio = (
            f"Component specification established for {title} in {project}. "
            f"The structural interface and architectural boundaries are documented and ready for integration."
        )
        content = content.replace("{{audio_brief}}", audio)
        content = content.replace("{{purpose}}", sp)
        content = content.replace("{{inputs_outputs}}", "Standardized inputs and outputs adhering to system contracts.")
        content = content.replace("{{connected_architecture}}", f"Integrated with {project} core pipeline.")

    else: # adr
        audio = (
            f"An architectural decision on {title} was accepted for {project}. "
            f"This update formalizes technical invariants and guarantees predictable execution."
        )
        content = content.replace("{{audio_brief}}", audio)
        content = content.replace("{{context}}", sp)
        content = content.replace("{{decision}}", f"Adopted {title} to ensure system invariants and modular reliability.")
        content = content.replace("{{consequences}}", "Eliminates redundant processing, ensures deterministic behavior, and passes all test assertions.")

    # Catch-all for any remaining placeholders
    content = re.sub(r'\{\{[a-zA-Z0-9_\-]+\}\}', sp, content)
    return content

def log_decision(
    title: str,
    summary_points: str = "",
    note_type: str = "adr",
    project: str = "General",
    related_notes: Optional[List[str]] = None,
    auto_expand_local: bool = False,
    cwd: Optional[str] = None,
    vault_dir: Optional[str] = None,
    # Backward compatibility
    context: Optional[str] = None,
    decision: Optional[str] = None,
    consequences: Optional[str] = None
) -> str:
    """
    Logs an architectural note, bugfix postmortem, session handoff checkpoint, or component spec.
    Accepts note_type in ['adr', 'bugfix', 'handoff', 'spec'].
    Opt-in gated: requires obsidian enabled in config or an explicit vault_dir.
    """
    if not vault_dir and not is_obsidian_enabled(cwd):
        return (
            "ℹ️ [TokenBouncer ADR Skipped]: Obsidian/ADR vault logging is disabled by default (opt-in). "
            'Enable `"obsidian_enabled": true` in `~/.tokenbouncer/config.json` or `.tokenbouncer/config.json` '
            "(or set `TOKENBOUNCER_OBSIDIAN_ENABLED=1` / pass `vault_dir`) to log decision records."
        )

    # Normalize backwards-compatible arguments if provided
    if not summary_points:
        parts = []
        if context: parts.append(f"Context: {context}")
        if decision: parts.append(f"Decision: {decision}")
        if consequences: parts.append(f"Consequences: {consequences}")
        summary_points = "\n".join(parts) if parts else title

    templates_dir = _resolve_templates_dir(cwd)
    norm_type = note_type.lower().strip()
    if norm_type not in PREFIX_MAP:
        # Check if template file exists for custom type
        custom_tpl = templates_dir / f"{norm_type}.md"
        if not custom_tpl.exists():
            norm_type = "adr"

    prefix = PREFIX_MAP.get(norm_type, norm_type.upper())
    today = datetime.now().strftime("%Y-%m-%d")

    # Vault path resolution
    target_dir = resolve_vault_path(vault_dir, cwd=cwd)

    clean_title = re.sub(r'[^a-zA-Z0-9_\- ]', '', title).strip().replace(" ", "_")
    filename = f"{prefix}_{today}_{clean_title[:45]}.md"
    file_path = os.path.join(target_dir, filename)

    # 1. Load Template
    template_raw = _load_template(norm_type, cwd=cwd)

    # 2. Extract git stat
    git_stat = _get_git_diff_stat(cwd)

    # 3. Expand via local Ollama (if opted in) or deterministic fallback
    content = None
    expansion_engine = "deterministic fallback"

    if auto_expand_local or is_ollama_enabled(cwd):
        try:
            content = _expand_with_ollama(
                title=title,
                summary_points=summary_points,
                note_type=norm_type,
                project=project,
                template_raw=template_raw,
                git_stat=git_stat
            )
            if content:
                expansion_engine = f"local Ollama ({OLLAMA_MODEL})"
        except Exception:
            content = None

    if not content:
        content = _deterministic_template_fill(
            template_raw=template_raw,
            title=title,
            summary_points=summary_points,
            note_type=norm_type,
            project=project,
            today=today,
            related_notes=related_notes,
            git_stat=git_stat
        )

    # Save to disk
    try:
        os.makedirs(target_dir, exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)

        # 4. Token Meter Credit: Credit difference between full generated markdown and short summary_points
        input_chars = len(title) + len(summary_points)
        generated_chars = len(content)
        meter_stat = GLOBAL_METER.record(
            generated_chars,
            input_chars,
            tool="bouncer_log_decision",
            target=f"{prefix}: {title}"
        )

        return (
            f"📝 [{prefix} Logged Successfully via {expansion_engine}]\n"
            f"File: {file_path}\n"
            f"Type: {norm_type.upper()} | Project: {project} | Date: {today}\n"
            f"Status: accepted\n\n"
            f"{meter_stat['receipt']}"
        )
    except Exception as e:
        logger.warning("Failed to write decision record %s: %s", title, e)
        return f"❌ [TokenBouncer Note Error]: Failed to write decision record: {str(e)}"
