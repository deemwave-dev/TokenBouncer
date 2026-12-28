"""
TokenBouncer — Consent-Gated Updater & Push Governance (updater.py)
===================================================================
Inbound:  Manual by default (`tokenbouncer update`). Background checks are opt-in
          (`auto_update: true` or `TOKENBOUNCER_AUTO_UPDATE=1`) and read-only (`git fetch`).
          Nothing is ever pulled until the user reviews the incoming commits (authors +
          messages, optional diff) and answers [y]. Exactly the reviewed commit is applied
          (ff-only), smoke-tested via pytest, and rolled back on failure.
          When installed as a wheel/pip package (no `.git` checkout), instructs the user
          to upgrade via pip/pipx and exits cleanly.
Outbound: `.githooks/pre-push` calls `guard_push`: only the maintainer may push to
          main/master, and every push is clean-room audited (secrets, personal paths,
          runtime files).

NOTE: Local hooks are a guardrail against accidents, not a security boundary (`--no-verify`
bypasses them). The hard lock is GitHub branch protection on `main`.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from tokenbouncer.config import get_logger, is_auto_update_enabled

logger = get_logger(__name__)

# SHA-256 of lowercased maintainer git emails. Stored hashed so no personal email lives in the repo.
MAINTAINER_EMAIL_SHA256 = {
    "224bc818408320911dcd8eb34052fd05563252eb8d26940a08604999c63ca687",  # @deemwave-dev
}
PROTECTED_REFS = {"refs/heads/main", "refs/heads/master"}
REMOTE, BRANCH = "origin", "main"
CHECK_INTERVAL_SECS = 4 * 3600
ZERO_SHA = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SMOKE_TESTS = ["tests/test_sanitizer.py", "tests/test_hook_boundary.py", "tests/test_updater.py"]
SOURCE_MARKER = Path.home() / ".tokenbouncer" / "source_repo.txt"


# ---------------------------------------------------------------- helpers

def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}  # never hang on a credential prompt
    return subprocess.run(
        ["git", *args], cwd=str(repo), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, env=env
    )


def _git_out(repo: Path, *args: str) -> str:
    res = _git(repo, *args)
    return res.stdout.strip() if res.returncode == 0 else ""


def is_maintainer(email: str) -> bool:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest() in MAINTAINER_EMAIL_SHA256


def _has_git_dir(path: Optional[Path]) -> bool:
    if path is None:
        return False
    return (Path(path) / ".git").exists()


def find_repo_root() -> Optional[Path]:
    """Locates the TokenBouncer source checkout (also works from the ~/.tokenbouncer/bin copy)."""
    candidates: List[Path] = []
    if os.environ.get("TOKENBOUNCER_SOURCE"):
        candidates.append(Path(os.environ["TOKENBOUNCER_SOURCE"]))
    candidates.extend(Path(__file__).resolve().parents)
    marker = Path.home() / ".tokenbouncer" / "source_repo.txt"
    try:
        marker_text = marker.read_text(encoding="utf-8").strip()
        if marker_text:
            candidates.append(Path(marker_text))
    except OSError as exc:
        logger.debug("Could not read source repo marker %s: %s", marker, exc)
    for p in candidates:
        try:
            if (p / ".git").exists() and "tokenbouncer" in (p / "pyproject.toml").read_text(encoding="utf-8").lower():
                return p.resolve()
        except OSError as exc:
            logger.debug("Skipping repo candidate %s: %s", p, exc)
            continue
    return None


def fetch(repo: Path, timeout: int) -> bool:
    """Read-only: updates remote-tracking refs only, never the working tree."""
    try:
        return _git(repo, "fetch", REMOTE, BRANCH, "--quiet", timeout=timeout).returncode == 0
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("Git fetch failed in %s: %s", repo, exc)
        return False


def pending_commits(repo: Path, target: str = f"{REMOTE}/{BRANCH}") -> List[Dict]:
    out = _git_out(repo, "log", f"HEAD..{target}", "--format=%h%x1f%an%x1f%ae%x1f%s")
    commits = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4:
            sha, author, email, subject = parts
            commits.append({"sha": sha, "author": author, "subject": subject, "external": not is_maintainer(email)})
    return commits


# ---------------------------------------------------------------- inbound: detection

def _state_paths(repo: Path):
    state = repo / ".tokenbouncer"
    return state, state / ".last_update_check", state / "update_status.json"


def _write_status(repo: Path, commits: List[Dict]) -> Dict:
    state, _, status_file = _state_paths(repo)
    status = {
        "updates_available": bool(commits),
        "commits_behind": len(commits),
        "external_authors": sorted({c["author"] for c in commits if c["external"]}),
        "latest_commit": commits[0]["sha"] if commits else None,
        "latest_message": commits[0]["subject"] if commits else None,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        state.mkdir(parents=True, exist_ok=True)
        status_file.write_text(json.dumps(status, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.debug("Failed to write update status file %s: %s", status_file, exc)
    return status


def read_update_status(repo: Optional[Path] = None) -> Optional[Dict]:
    resolved_repo = Path(repo) if repo is not None else find_repo_root()
    if not _has_git_dir(resolved_repo):
        return None
    status_file = _state_paths(resolved_repo)[2]
    try:
        return json.loads(status_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("Failed to read update status from %s: %s", status_file, exc)
        return None


def check_for_updates(repo: Optional[Path] = None, force: bool = False, timeout: int = 3) -> Optional[Dict]:
    """Throttled (4h), read-only update check. Fails open (returns None) when offline or non-git."""
    resolved_repo = Path(repo) if repo is not None else find_repo_root()
    if not _has_git_dir(resolved_repo):
        logger.debug("Skipping update check: no git checkout detected.")
        return None
    state, stamp, _ = _state_paths(resolved_repo)
    if not force and stamp.exists() and time.time() - stamp.stat().st_mtime < CHECK_INTERVAL_SECS:
        return read_update_status(resolved_repo)
    try:
        state.mkdir(parents=True, exist_ok=True)
        stamp.touch()  # stamp before fetching so offline machines don't retry on every launch
    except OSError as exc:
        logger.debug("Failed to touch update stamp %s: %s", stamp, exc)
    if not fetch(resolved_repo, timeout):
        return None
    return _write_status(resolved_repo, pending_commits(resolved_repo))


def update_notice(status: Optional[Dict]) -> str:
    if not status or not status.get("updates_available"):
        return ""
    ext = status.get("external_authors") or []
    who = f" incl. external contributor(s): {', '.join(ext)}" if ext else ""
    return (
        f"🔔 Update available: {status['commits_behind']} new commit(s){who}. "
        f"Run 'tokenbouncer update' to review."
    )


def start_background_check(repo_dir: Optional[Path] = None, force: bool = False) -> None:
    """Opt-in fire-and-forget check for long-lived processes (MCP server).

    Manual by default: does nothing unless `auto_update: true` (or `TOKENBOUNCER_AUTO_UPDATE=1`)
    is explicitly enabled, or `force=True` is passed. Also returns cleanly when `.git` is absent.
    """
    if os.environ.get("TOKENBOUNCER_NO_UPDATE_CHECK") == "1":
        return
    cwd_arg = str(repo_dir) if repo_dir is not None else None
    if not force and not is_auto_update_enabled(cwd_arg):
        return

    resolved_repo = Path(repo_dir) if repo_dir is not None else find_repo_root()
    if not _has_git_dir(resolved_repo):
        logger.debug("Skipping background update check: no git checkout detected.")
        return

    def _run():
        try:
            check_for_updates(repo=resolved_repo, force=force)
        except Exception as exc:
            logger.debug("Background update check failed: %s", exc)

    threading.Thread(target=_run, name="tokenbouncer-update-check", daemon=True).start()


# ---------------------------------------------------------------- inbound: consent-gated apply

def run_update(
    check_only: bool = False,
    assume_yes: bool = False,
    repo: Optional[Path] = None,
    input_fn: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
) -> int:
    resolved_repo = Path(repo) if repo is not None else find_repo_root()
    if not _has_git_dir(resolved_repo):
        out(
            "ℹ️ TokenBouncer is installed as a package (no git checkout found).\n"
            "   Upgrade via pip:  pip install --upgrade tokenbouncer\n"
            "   Or via pipx:      pipx upgrade tokenbouncer"
        )
        return 0
    repo = resolved_repo

    branch = _git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != BRANCH:
        out(f"⚠️ Checkout is on '{branch}', not '{BRANCH}'. Switch branches before updating. Nothing changed.")
        return 1

    out(f"🔍 Checking {REMOTE}/{BRANCH} (read-only fetch)...")
    if not fetch(repo, timeout=30):
        out("⚠️ Could not reach the remote (offline or no access). Nothing changed.")
        return 1

    target = _git_out(repo, "rev-parse", f"{REMOTE}/{BRANCH}")
    commits = pending_commits(repo, target)
    ahead = _git_out(repo, "rev-list", "--count", f"{target}..HEAD")
    if commits and ahead not in ("", "0"):
        out(
            f"⚠️ Local and remote histories have diverged ({ahead} local-only commit(s)). "
            "Resolve manually (e.g. push or rebase). Nothing changed."
        )
        return 1

    _write_status(repo, commits)
    if not commits:
        out("✅ TokenBouncer is up to date.")
        return 0

    out(f"\n📦 {len(commits)} incoming update(s) from {REMOTE}/{BRANCH}:")
    for c in commits:
        flag = "  ⚠️ external" if c["external"] else ""
        out(f"   • {c['sha']}  {c['author']}: {c['subject']}{flag}")
    if any(c["external"] for c in commits):
        out("\n⚠️ This update contains changes from external contributor(s). Review before applying.")
    if check_only:
        return 0

    if _git_out(repo, "status", "--porcelain", "--untracked-files=no"):
        out("⚠️ You have uncommitted changes to tracked files. Commit or stash them first. Nothing changed.")
        return 1

    if not assume_yes:
        if input_fn is input and not sys.stdin.isatty():
            out("ℹ️ Non-interactive session: re-run with --yes to apply. Nothing changed.")
            return 1
        while True:
            try:
                answer = input_fn("\nProceed with update? [y]es / [v]iew diff / [N]o: ").strip().lower()
            except (EOFError, KeyboardInterrupt) as exc:
                logger.debug("Update confirmation interrupted: %s", exc)
                answer = "n"
            if answer == "v":
                subprocess.run(["git", "diff", f"HEAD..{target}"], cwd=str(repo), stdin=subprocess.DEVNULL)
                continue
            if answer in ("y", "yes"):
                break
            out("❎ Update cancelled. Nothing changed.")
            return 0

    old_head = _git_out(repo, "rev-parse", "HEAD")
    # Merge exactly the reviewed commit — a fresh `git pull` could pick up commits pushed after review.
    merged = _git(repo, "merge", "--ff-only", target)
    if merged.returncode != 0:
        out(f"❌ Fast-forward failed: {merged.stderr.strip()}. Nothing changed.")
        return 1

    tests = [t for t in SMOKE_TESTS if (repo / t).exists()]
    if tests:
        out("🧪 Running smoke tests on the new version...")
        try:
            res = subprocess.run(
                [sys.executable, "-m", "pytest", *tests],
                cwd=str(repo),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("Smoke tests timed out after %ss in %s: %s", exc.timeout, repo, exc)
            _git(repo, "reset", "--hard", old_head)  # tree was verified clean above; untracked files untouched
            out(
                f"❌ Smoke tests timed out after {exc.timeout}s on the new version — "
                "rolled back to the previous version."
            )
            return 1
        if res.returncode != 0:
            _git(repo, "reset", "--hard", old_head)  # tree was verified clean above; untracked files untouched
            out("❌ Smoke tests failed on the new version — rolled back to the previous version.")
            combined = "\n".join(part for part in (res.stdout, res.stderr) if part).strip()
            if combined:
                out(combined[-1500:])
            return 1

    if (repo / "tokenbouncer" / "install.py").exists():
        # Run in a fresh interpreter so the *new* install.py does the relocation
        try:
            subprocess.run(
                [sys.executable, "-c", "from tokenbouncer.install import relocate_to_permanent_bin as r; r()"],
                cwd=str(repo),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=120,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("Post-update relocation skipped due to error: %s", exc)
    _git(repo, "config", "core.hooksPath", ".githooks")
    _write_status(repo, [])
    out(f"✅ Updated {old_head[:7]} → {target[:7]}. Restart your AI IDE to load the new MCP server.")
    return 0


# ---------------------------------------------------------------- outbound: pre-push guard

def guard_push(stdin_text: str, repo: Optional[Path] = None, err: Optional[Callable[[str], None]] = None) -> int:
    """Called by .githooks/pre-push with git's '<local ref> <local sha> <remote ref> <remote sha>' lines."""
    repo = repo or Path.cwd()
    err = err or (lambda m: print(m, file=sys.stderr))
    email = _git_out(repo, "config", "user.email")

    for line in stdin_text.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        _, local_sha, remote_ref, remote_sha = parts

        if remote_ref in PROTECTED_REFS and not is_maintainer(email):
            branch = remote_ref.rsplit("/", 1)[-1]
            err("\n" + "=" * 70)
            err(f"🚫 DIRECT PUSH TO '{branch}' IS RESTRICTED TO THE MAINTAINER (@deemwave-dev)")
            err("=" * 70)
            err("Please push a feature branch and open a Pull Request instead:")
            err("   git checkout -b feature/your-change")
            err("   git push origin feature/your-change")
            err("=" * 70 + "\n")
            return 1

        if local_sha == ZERO_SHA:
            continue  # branch deletion: nothing to audit

        # Audit exactly what leaves the machine. Fall back to the full tree when the remote base is
        # unknown locally (new branch, or rewritten history after git-filter-repo).
        base = remote_sha
        if base == ZERO_SHA or _git(repo, "cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
            base = EMPTY_TREE
        audit = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "clean_room_audit.py"), "--range", f"{base}..{local_sha}"],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
        )
        if audit.returncode != 0:
            return 1
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    if "--guard-push" in sys.argv:
        sys.exit(guard_push(sys.stdin.read()))
    sys.exit(run_update(check_only="--check" in sys.argv, assume_yes="--yes" in sys.argv))
