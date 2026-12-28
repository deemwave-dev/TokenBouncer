"""
TokenBouncer — Live & Persistent Token Savings Meter (meter.py)
==============================================================
Tracks bytes and characters intercepted vs returned across tools, calculates
transparent token deltas (4 bytes/token on actual outputs), persists lifetime
stats atomically to disk, and formats lightweight 1-line receipts.
"""

import os
import sys
import time
import json
import re
import uuid
import tempfile
import threading
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, List, Optional, Union
from tokenbouncer.config import get_logger, get_tokenbouncer_dir, get_project_root

logger = get_logger(__name__)

SECONDS_PER_1K_SAVED_TOKENS = 2.0
SECONDS_PER_BLOCKED_LOOP = 60
_FILE_BASELINE_TOOLS = frozenset({"bouncer_peek", "bouncer_scout"})


def calculate_est_time_saved_seconds(saved_tokens: int = 0, blocked_loops: int = 0) -> int:
    """
    Conservative wall-clock time-saved heuristic in seconds:
    - ~2s per 1,000 deduplicated saved tokens (avoided prompt prefill & long-context turn latency).
    - ~60s per pre-execution blocked failure loop (avoided failing command run + wasted retry turn).
    - Calls with 0 net saved tokens add 0s.
    """
    token_secs = int((max(0, int(saved_tokens)) * SECONDS_PER_1K_SAVED_TOKENS) // 1000)
    loop_secs = max(0, int(blocked_loops)) * SECONDS_PER_BLOCKED_LOOP
    return token_secs + loop_secs


def format_time_saved(seconds: int) -> str:
    """Format elapsed seconds into a human-readable wall-clock duration."""
    total = int(round(seconds))
    if total <= 0:
        return "0m"
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    hours = total // 3600
    minutes = (total % 3600) // 60
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"

_URI_SCHEME_RE = re.compile(
    r"(?i)\b(?:https?|postgresql|postgres|mysql|rediss?|mongodb(?:\+srv)?|amqps?)://"
)
_URI_STOP_RE = re.compile(r"""[\s"'<>`,;]""")

# Pre-compiled O(n) ReDoS-safe secret patterns (Steps 3 & 4)
_STEP3_KV_SECRET_RE = re.compile(
    r"(?i)(?<![a-zA-Z0-9_.-])"
    r'((?:[a-z0-9_.-]{0,64}(?:token|secret|password|passwd|pwd|bearer)|'
    r'(?:[a-z0-9_.-]{0,64}[_-])?(?:api_?key|private_?key|access_?key|secret_?key|client_?key|auth_?key|ssh_?key|key|pass|auth))["\']?)'
    r'(\s{0,8}[:=]\s{0,8})(["\']?[A-Za-z0-9_\-\.~+/]{8,}=*["\']?)'
)
_STEP4_CLI_AUTH_RE = re.compile(
    r'(?i)((?:(?:^|(?<=[\s"\'(\[{;,]))--?[a-z0-9_-]{0,64}(?:token|key|secret|password|pass|passwd|pwd|auth))|\b(?:Bearer|Basic))'
    r'([ \t]{1,16})(["\']?[A-Za-z0-9_\-\.~+/]{8,}=*["\']?)'
)


def _mask_single_uri(scheme: str, rest: str) -> str:
    """
    Linear-time O(n) URI credential masker for a single bounded URI candidate.
    Uses the last '@' before the host so passwords containing special characters
    (!@#$%^&*~+=/?) and multiple '@' signs are masked cleanly without ReDoS risk.
    """
    at_idx = rest.rfind("@")
    if at_idx == -1:
        return f"{scheme}{rest}"
    userinfo = rest[:at_idx]
    host_part = rest[at_idx + 1:]
    if not host_part:
        return f"{scheme}{rest}"
    colon_idx = userinfo.find(":")
    if colon_idx == -1:
        return f"{scheme}{rest}"
    username = userinfo[:colon_idx]
    password = userinfo[colon_idx + 1:]
    if not password or any(ch in username for ch in "/?#@"):
        return f"{scheme}{rest}"
    return f"{scheme}[REDACTED]@{host_part}"


def _redact_credential_uris(text: str) -> str:
    """
    Scan each `scheme://` occurrence individually in O(n) time, stopping each URI
    candidate before whitespace, quotes, `<>`, backticks, `,`, `;`, OR the next `scheme://`.
    Prevents comma-separated or query-embedded URIs from merging and leaking credentials.
    """
    matches = list(_URI_SCHEME_RE.finditer(text))
    if not matches:
        return text

    out_parts: List[str] = []
    cursor = 0
    total = len(matches)
    text_len = len(text)

    for idx, m in enumerate(matches):
        scheme_start = m.start()
        scheme_end = m.end()
        if scheme_start < cursor:
            continue

        next_scheme_start = matches[idx + 1].start() if idx + 1 < total else text_len
        stop_match = _URI_STOP_RE.search(text, scheme_end, next_scheme_start)
        uri_end = stop_match.start() if stop_match is not None else next_scheme_start

        out_parts.append(text[cursor:scheme_start])
        out_parts.append(_mask_single_uri(m.group(0), text[scheme_end:uri_end]))
        cursor = uri_end

    out_parts.append(text[cursor:])
    return "".join(out_parts)


def sanitize_secrets(text: str) -> str:
    """
    Redacts credentials, private keys, API tokens, and URI/basic-auth secrets from raw text
    without rewriting ordinary filesystem paths (safe for cached command logs before disk write).
    """
    if not text:
        return ""

    s = str(text)

    # 1. PEM private key blocks
    s = re.sub(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        "[REDACTED_PRIVATE_KEY]",
        s,
    )

    # 2. URLs and DB/message-broker URIs with embedded credentials (O(n), ReDoS-safe)
    s = _redact_credential_uris(s)

    # 3. Key-value secret assignments (env vars, YAML/JSON keys, CLI --flag=val, $token = 'val')
    s = _STEP3_KV_SECRET_RE.sub(r"\1\2[REDACTED]", s)

    # 4. Space-separated CLI secret flags (--token xyz, --api-key xyz) and HTTP auth schemes (Bearer xyz)
    s = _STEP4_CLI_AUTH_RE.sub(r"\1\2[REDACTED]", s)

    # 5. Known high-entropy token prefixes (even without key names)
    s = re.sub(r"gh[pousr]_[A-Za-z0-9_]{20,}", "[REDACTED_GH_TOKEN]", s)
    s = re.sub(r"github_pat_[A-Za-z0-9_]{30,}", "[REDACTED_GH_PAT]", s)
    s = re.sub(r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{20,}", "[REDACTED_API_KEY]", s)
    s = re.sub(r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}", "[REDACTED_STRIPE_KEY]", s)
    s = re.sub(r"AKIA[0-9A-Z]{16}", "[REDACTED_AWS_KEY]", s)
    s = re.sub(r"AIzaSy[A-Za-z0-9_\-]{33}", "[REDACTED_GOOGLE_KEY]", s)
    s = re.sub(r"xox[baprs]-[A-Za-z0-9\-]{16,}", "[REDACTED_SLACK_TOKEN]", s)
    s = re.sub(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "[REDACTED_JWT]", s)

    return s


def sanitize_log_text(text: str) -> str:
    r"""
    Sanitizes arbitrary text (command line, tool targets, errors) before recording to stats or dashboard:
    1. Key-value secrets: prefixed env vars (API_KEY=x), assignments (token: x), CLI flags (--token x, Bearer x)
    2. Known Token Prefixes & PEM blocks: ghp_, gho_, github_pat_, sk-, AKIA, AIzaSy, JWT, PRIVATE KEY, etc.
    3. User Home Paths & Machine Username: replaces C:\Users\<user> or /home/<user> with ~
    4. URL credentials: https://user:pass@host -> https://[REDACTED]@host
    """
    if not text:
        return ""

    s = sanitize_secrets(text)

    # 4. User home path normalization
    try:
        home_path = Path.home().resolve()
        home_str = str(home_path)
        if home_str and len(home_str) > 3:
            s = s.replace(home_str, "~")
            s = s.replace(home_str.replace("\\", "/"), "~")
    except Exception as exc:
        logger.warning("User home path normalization skipped: %s", exc)

    # 5. Cross-platform user home path scrubbing (Windows & Unix, independent of host OS/user)
    s = re.sub(r'[A-Za-z]:[/\\]Users[/\\][^/\\\s"\'<>|]+', '~', s, flags=re.IGNORECASE)
    s = re.sub(r'(?<![A-Za-z0-9_])/(?:Users|home)/[^/\\\s"\'<>|]+', '~', s)

    # 6. Clean-room keywords
    s = re.sub(r'Audio' + r'Concierge|Mind' + r' Concierge', 'Audio_Companion', s, flags=re.IGNORECASE)

    return s

def _stats_path(cwd: Optional[Union[str, Path]] = None) -> Path:
    return get_tokenbouncer_dir(str(cwd) if cwd is not None else None) / "stats.json"

def _hud_state_path(cwd: Optional[Union[str, Path]] = None) -> Path:
    return get_tokenbouncer_dir(str(cwd) if cwd is not None else None) / "hud_state.json"

def _disabled_sentinel_path() -> Path:
    return get_tokenbouncer_dir() / "disabled"


def _global_stats_dir() -> Optional[Path]:
    """Return the global cross-project stats directory, or None when isolated in tests."""
    global_dir = os.environ.get("TOKENBOUNCER_GLOBAL_DIR")
    if global_dir:
        return Path(global_dir).expanduser().resolve()
    if (
        os.environ.get("TOKENBOUNCER_DIR")
        or os.environ.get("TOKENBOUNCER_STATE_DIR")
        or os.environ.get("TOKENBOUNCER_TEST_MODE") == "1"
    ):
        return None
    return Path.home() / ".tokenbouncer"

def is_tokenbouncer_disabled(prompt_text: Optional[str] = None) -> bool:
    """
    Checks whether TokenBouncer interception is temporarily disabled via:
    1. Environment variable: TOKENBOUNCER_DISABLE=1 or TOKENBOUNCER_BYPASS=1
    2. File switch: .tokenbouncer/disabled exists (via `tokenbouncer off`)
    3. In-chat prompt prefix: prompt starts with [no-bouncer], [raw], or [bypass]
    """
    if os.environ.get("TOKENBOUNCER_DISABLE") == "1" or os.environ.get("TOKENBOUNCER_BYPASS") == "1":
        return True
    if _disabled_sentinel_path().exists():
        return True
    if prompt_text:
        lower_p = prompt_text.strip().lower()
        if lower_p.startswith(("[no-bouncer]", "[raw]", "[bypass]", "--no-bouncer")):
            return True
    return False

def set_tokenbouncer_disabled(disabled: bool) -> None:
    """Enables or disables TokenBouncer via the disabled sentinel file in the active state dir."""
    tb_dir = get_tokenbouncer_dir()
    tb_dir.mkdir(parents=True, exist_ok=True)
    disabled_path = _disabled_sentinel_path()
    if disabled:
        _atomic_write_text(disabled_path, f"disabled at {datetime.now().isoformat()}\n")
    else:
        if disabled_path.exists():
            try:
                disabled_path.unlink()
            except OSError as exc:
                logger.warning("Failed to unlink disabled sentinel %s: %s", disabled_path, exc)


def _atomic_write_text(dest_path: Path, text: str) -> None:
    """Atomically writes text to dest_path via a unique sibling NamedTemporaryFile and os.replace."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest_path.parent),
            prefix=f".{dest_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = Path(f.name)
            f.write(text)
            f.flush()
        last_exc: Optional[PermissionError] = None
        for _ in range(3):
            try:
                os.replace(temp_path, dest_path)
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.001)
        if last_exc is not None:
            logger.warning("Failed atomic replace into %s after retries: %s", dest_path, last_exc)
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError as exc:
                logger.warning("Failed to clean up temp file %s: %s", temp_path, exc)


def write_hud_state(data: Dict[str, Any], cwd: Optional[Union[str, Path]] = None) -> None:
    """Writes HUD state atomically to hud_state.json in the active state directory."""
    try:
        hud_path = _hud_state_path(cwd)
        _atomic_write_text(hud_path, json.dumps(data))
    except Exception as exc:
        logger.warning("Failed to write HUD state: %s", exc)

def read_hud_state(cwd: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Reads HUD state from hud_state.json with a 3-attempt backoff."""
    hud_path = _hud_state_path(cwd)
    if not hud_path.exists():
        return {}
    last_exc: Optional[Exception] = None
    for _ in range(3):
        try:
            with open(hud_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (PermissionError, json.JSONDecodeError) as exc:
            last_exc = exc
            time.sleep(0.001)
    if last_exc is not None:
        logger.warning("Failed to read HUD state from %s after retries: %s", hud_path, last_exc)
    return {}

def emit_hud_pill(pill_text: str) -> None:
    """
    Emits an ANSI HUD pill directly to the human developer's console without
    polluting the LLM's context window or tool stdout.
    - If TOKENBOUNCER_TEST_MODE=1: routes to sys.stderr for deterministic unit test assertions.
    - Live execution: writes directly to CONOUT$ (Windows) or /dev/tty (Unix).
    - Fallback: writes to sys.stderr on headless environments or OSError.
    """
    if os.environ.get("TOKENBOUNCER_TEST_MODE") == "1":
        sys.stderr.write(pill_text + "\n")
        sys.stderr.flush()
        return

    try:
        console_path = "CONOUT$" if os.name == "nt" else "/dev/tty"
        with open(console_path, "w", encoding="utf-8", errors="ignore") as tty:
            tty.write(pill_text + "\n")
    except OSError:
        try:
            sys.stderr.write(pill_text + "\n")
            sys.stderr.flush()
        except Exception as exc:
            logger.warning("Failed to emit HUD pill to stderr: %s", exc)

class TokenMeter:
    """Thread-safe cumulative and lifetime savings meter."""

    BYTES_PER_TOKEN = 4
    CHARS_PER_TOKEN = 4

    def __init__(self):
        self._lock = threading.Lock()
        self._session_chars_in = 0
        self._session_chars_out = 0
        self._session_bytes_in = 0
        self._session_bytes_out = 0
        self._session_saved_bytes = 0
        self._session_calls = 0
        self._session_id: str = uuid.uuid4().hex[:12]
        self._session_updated_at: Optional[str] = None
        self._session_file_baselines: Dict[str, int] = {}
        self._lifetime_chars_in = 0
        self._lifetime_chars_out = 0
        self._lifetime_bytes_in = 0
        self._lifetime_bytes_out = 0
        self._lifetime_saved_bytes = 0
        self._lifetime_calls = 0
        self._lifetime_blocked_loops: int = 0
        self._lifetime_tokens_saved = 0
        self._estimated_usd_saved = 0.0
        self._est_time_saved_seconds: int = 0
        self._recent_events: List[Dict[str, Any]] = []
        self._loaded_stats_path: Optional[Path] = None
        self._load_lifetime_stats()

    @property
    def session_bytes_in(self) -> int:
        return self._session_bytes_in

    @property
    def session_bytes_out(self) -> int:
        return self._session_bytes_out

    @property
    def session_saved_bytes(self) -> int:
        return self._session_saved_bytes

    @property
    def lifetime_bytes_in(self) -> int:
        return self._lifetime_bytes_in

    @property
    def lifetime_bytes_out(self) -> int:
        return self._lifetime_bytes_out

    @property
    def lifetime_saved_bytes(self) -> int:
        return self._lifetime_saved_bytes

    def _load_lifetime_stats(self, cwd: Optional[Union[str, Path]] = None):
        """Loads lifetime stats from disk."""
        stats_path = _stats_path(cwd)
        self._loaded_stats_path = stats_path
        self._lifetime_chars_in = 0
        self._lifetime_chars_out = 0
        self._lifetime_bytes_in = 0
        self._lifetime_bytes_out = 0
        self._lifetime_saved_bytes = 0
        self._lifetime_calls = 0
        self._lifetime_blocked_loops = 0
        self._lifetime_tokens_saved = 0
        self._estimated_usd_saved = 0.0
        self._est_time_saved_seconds = 0
        self._recent_events = []
        try:
            if stats_path.exists():
                with open(stats_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._lifetime_chars_in = int(data.get("chars_in", 0))
                    self._lifetime_chars_out = int(data.get("chars_out", 0))
                    self._lifetime_bytes_in = int(data.get("lifetime_bytes_in", self._lifetime_chars_in))
                    self._lifetime_bytes_out = int(data.get("lifetime_bytes_out", self._lifetime_chars_out))
                    self._lifetime_saved_bytes = int(
                        data.get(
                            "lifetime_saved_bytes",
                            max(0, self._lifetime_bytes_in - self._lifetime_bytes_out),
                        )
                    )
                    self._lifetime_calls = int(data.get("calls", data.get("lifetime_calls", 0)))
                    self._lifetime_blocked_loops = int(data.get("blocked_loops", 0))
                    self._recent_events = data.get("recent_events", [])
                    self._lifetime_tokens_saved = int(
                        data.get(
                            "lifetime_tokens_saved",
                            data.get("lifetime_saved_tokens", self._lifetime_saved_bytes // self.BYTES_PER_TOKEN),
                        )
                    )
                    self._estimated_usd_saved = round(self._lifetime_tokens_saved * (3.00 / 1_000_000), 2)
                    self._est_time_saved_seconds = calculate_est_time_saved_seconds(
                        self._lifetime_tokens_saved, self._lifetime_blocked_loops
                    )
                    disk_cs = data.get("current_session")
                    if isinstance(disk_cs, dict) and isinstance(disk_cs.get("file_baselines"), dict):
                        if not self._session_file_baselines:
                            self._session_file_baselines = {
                                str(k): int(v)
                                for k, v in disk_cs["file_baselines"].items()
                                if isinstance(v, (int, float))
                            }
        except Exception as exc:
            logger.warning("Failed to load lifetime stats from %s: %s", stats_path, exc)

    def _save_lifetime_stats(self, cwd: Optional[Union[str, Path]] = None):
        """Atomically persists lifetime stats to disk (strictly fail-open)."""
        stats_path = _stats_path(cwd)
        stats_dir = stats_path.parent
        try:
            stats_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "chars_in": self._lifetime_chars_in,
                "chars_out": self._lifetime_chars_out,
                "session_bytes_in": self._session_bytes_in,
                "session_bytes_out": self._session_bytes_out,
                "session_saved_bytes": self._session_saved_bytes,
                "current_session": {
                    "tokens_saved": self._session_saved_bytes // self.BYTES_PER_TOKEN,
                    "calls": self._session_calls,
                    "session_id": self._session_id,
                    "updated_at": self._session_updated_at or datetime.now().isoformat(),
                    "file_baselines": dict(list(self._session_file_baselines.items())[-500:]),
                },
                "lifetime_bytes_in": self._lifetime_bytes_in,
                "lifetime_bytes_out": self._lifetime_bytes_out,
                "lifetime_saved_bytes": self._lifetime_saved_bytes,
                "calls": self._lifetime_calls,
                "lifetime_tokens_saved": self._lifetime_tokens_saved,
                "lifetime_saved_tokens": self._lifetime_tokens_saved,
                "lifetime_calls": self._lifetime_calls,
                "blocked_loops": self._lifetime_blocked_loops,
                "estimated_usd_saved": self._estimated_usd_saved,
                "est_time_saved_seconds": self._est_time_saved_seconds,
                "recent_events": self._recent_events,
            }
            stats_json = json.dumps(payload, indent=2)
            _atomic_write_text(stats_path, stats_json)
            self._loaded_stats_path = stats_path

            # Write live_stats.js for dynamic non-reloading Dashboard sync
            live_js_path = stats_dir / "live_stats.js"
            live_payload = json.dumps(payload)
            live_js_content = f"window.__TB_LIVE_DATA__ = {live_payload};\nif (typeof window.applyLiveStats === 'function') {{ window.applyLiveStats(window.__TB_LIVE_DATA__); }}"
            _atomic_write_text(live_js_path, live_js_content)

            try:
                if not os.environ.get("TOKENBOUNCER_DIR") and (Path.home() / ".tokenbouncer" / "bin").exists():
                    bin_tb_dir = Path.home() / ".tokenbouncer" / "bin" / ".tokenbouncer"
                    if bin_tb_dir.exists() and bin_tb_dir.resolve() != stats_dir.resolve():
                        _atomic_write_text(bin_tb_dir / "stats.json", stats_json)
                        _atomic_write_text(bin_tb_dir / "live_stats.js", live_js_content)
            except Exception as exc:
                logger.warning("Failed to mirror lifetime stats to bin dir: %s", exc)
            return payload
        except Exception as exc:
            logger.warning("Failed to save lifetime stats to %s: %s", stats_path, exc)
            return None

    def _update_global_stats(
        self,
        chars_in: int,
        chars_out: int,
        bytes_in: int,
        bytes_out: int,
        saved_bytes: int,
        saved_tokens: int,
        event_entry: Optional[Dict[str, Any]],
        local_payload: Optional[Dict[str, Any]],
        blocked_loop: bool = False,
    ) -> None:
        """Incrementally aggregate stats across all projects into global_stats.json (fail-open)."""
        global_dir = _global_stats_dir()
        if global_dir is None:
            return
        try:
            global_dir.mkdir(parents=True, exist_ok=True)
            global_stats_path = global_dir / "global_stats.json"
            global_live_path = global_dir / "global_live_stats.js"

            if global_stats_path.exists():
                with open(global_stats_path, "r", encoding="utf-8") as f:
                    global_data = json.load(f)
                global_data["chars_in"] = int(global_data.get("chars_in", 0)) + chars_in
                global_data["chars_out"] = int(global_data.get("chars_out", 0)) + chars_out
                global_data["lifetime_bytes_in"] = int(global_data.get("lifetime_bytes_in", 0)) + bytes_in
                global_data["lifetime_bytes_out"] = int(global_data.get("lifetime_bytes_out", 0)) + bytes_out
                global_data["lifetime_saved_bytes"] = int(global_data.get("lifetime_saved_bytes", 0)) + saved_bytes
                new_calls = int(global_data.get("calls", global_data.get("lifetime_calls", 0))) + 1
                global_data["calls"] = new_calls
                global_data["lifetime_calls"] = new_calls
                new_tokens = int(
                    global_data.get("lifetime_tokens_saved", global_data.get("lifetime_saved_tokens", 0))
                ) + saved_tokens
                global_data["lifetime_tokens_saved"] = new_tokens
                global_data["lifetime_saved_tokens"] = new_tokens
                global_data["estimated_usd_saved"] = round(new_tokens * (3.00 / 1_000_000), 2)
                new_blocked_loops = int(global_data.get("blocked_loops", 0)) + (1 if blocked_loop else 0)
                global_data["blocked_loops"] = new_blocked_loops
                global_data["est_time_saved_seconds"] = calculate_est_time_saved_seconds(
                    new_tokens, new_blocked_loops
                )
                global_data.pop("quota_hours_rescued", None)
                if local_payload:
                    for key in ("session_bytes_in", "session_bytes_out", "session_saved_bytes", "current_session"):
                        if key in local_payload:
                            global_data[key] = local_payload[key]
                recent_events = list(global_data.get("recent_events", []))
                if event_entry is not None:
                    recent_events.insert(0, event_entry)
                global_data["recent_events"] = recent_events[:15]
            else:
                global_data = dict(local_payload) if local_payload else {}
                global_data["recent_events"] = list(global_data.get("recent_events", []))[:15]

            _atomic_write_text(global_stats_path, json.dumps(global_data, indent=2))
            live_payload = json.dumps(global_data)
            live_js_content = (
                f"window.__TB_LIVE_DATA__ = {live_payload};\n"
                f"if (typeof window.applyLiveStats === 'function') {{ window.applyLiveStats(window.__TB_LIVE_DATA__); }}"
            )
            _atomic_write_text(global_live_path, live_js_content)
        except Exception as exc:
            logger.warning("Failed to update global stats in %s: %s", global_dir, exc)

    @staticmethod
    def _normalize_file_baseline_key(
        tool: str,
        target: str,
        cwd: Optional[Union[str, Path]] = None,
        file_key: Optional[str] = None,
    ) -> Optional[str]:
        """Return a canonical per-session file key for deduplicating repeated file reads/peeks."""
        if tool not in _FILE_BASELINE_TOOLS:
            return None
        raw = (file_key or target or "").strip()
        if not raw or raw.startswith("#"):
            return None
        if raw.endswith(" [fast-path]"):
            raw = raw[: -len(" [fast-path]")].strip()
        if not raw:
            return None
        try:
            p = Path(raw)
            if not p.is_absolute() and cwd is not None:
                p = Path(cwd) / p
            norm = p.resolve(strict=False).as_posix()
        except OSError:
            norm = raw.replace("\\", "/")
        return norm.lower() if os.name == "nt" else norm

    def record(
        self,
        chars_in: int,
        chars_out: int,
        tool: str = "generic",
        target: str = "",
        bytes_in: Optional[int] = None,
        bytes_out: Optional[int] = None,
        cwd: Optional[Union[str, Path]] = None,
        blocked_loop: bool = False,
        file_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Record an interception turn using transparent raw bytes & 4-bytes/token delta.
        Deduplicates per-file baseline savings within a session so peeking the same
        large file repeatedly never credits its full-file baseline more than once.
        Returns dict with turn, session, and lifetime byte/token statistics.
        """
        with self._lock:
            stats_path = _stats_path(cwd)
            if self._loaded_stats_path != stats_path:
                self._load_lifetime_stats(cwd=cwd)
            try:
                if stats_path.exists():
                    with open(stats_path, "r", encoding="utf-8") as f:
                        disk_data = json.load(f)
                    disk_calls = int(disk_data.get("calls", disk_data.get("lifetime_calls", 0)))
                    if disk_calls > self._lifetime_calls:
                        self._lifetime_chars_in = int(disk_data.get("chars_in", self._lifetime_chars_in))
                        self._lifetime_chars_out = int(disk_data.get("chars_out", self._lifetime_chars_out))
                        self._lifetime_bytes_in = int(disk_data.get("lifetime_bytes_in", self._lifetime_chars_in))
                        self._lifetime_bytes_out = int(disk_data.get("lifetime_bytes_out", self._lifetime_chars_out))
                        self._lifetime_saved_bytes = int(
                            disk_data.get(
                                "lifetime_saved_bytes",
                                max(0, self._lifetime_bytes_in - self._lifetime_bytes_out),
                            )
                        )
                        self._lifetime_calls = disk_calls
                        self._lifetime_blocked_loops = int(
                            disk_data.get("blocked_loops", self._lifetime_blocked_loops)
                        )
                        self._recent_events = disk_data.get("recent_events", self._recent_events)
                    disk_cs = disk_data.get("current_session")
                    if isinstance(disk_cs, dict) and isinstance(disk_cs.get("file_baselines"), dict):
                        for k, v in disk_cs["file_baselines"].items():
                            if isinstance(v, (int, float)):
                                prev_v = self._session_file_baselines.get(str(k), 0)
                                if int(v) > prev_v:
                                    self._session_file_baselines[str(k)] = int(v)
            except Exception as exc:
                logger.warning("Failed to sync lifetime stats from %s: %s", stats_path, exc)

            safe_chars_in = max(0, int(chars_in))
            safe_chars_out = max(0, int(chars_out))
            raw_bytes_in = max(0, int(bytes_in)) if bytes_in is not None else safe_chars_in
            raw_bytes_out = max(0, int(bytes_out)) if bytes_out is not None else safe_chars_out

            bkey = self._normalize_file_baseline_key(tool, target, cwd=cwd, file_key=file_key)
            deduped_repeat = False
            if bkey is not None and raw_bytes_in > 0:
                credited_baseline = self._session_file_baselines.get(bkey, 0)
                if credited_baseline >= raw_bytes_in:
                    deduped_repeat = True
                    effective_bytes_in = raw_bytes_out
                    effective_chars_in = safe_chars_out
                elif credited_baseline > 0:
                    uncredited_delta = raw_bytes_in - credited_baseline
                    effective_bytes_in = min(raw_bytes_in, raw_bytes_out + uncredited_delta)
                    effective_chars_in = min(safe_chars_in, safe_chars_out + uncredited_delta)
                    self._session_file_baselines[bkey] = raw_bytes_in
                else:
                    effective_bytes_in = raw_bytes_in
                    effective_chars_in = safe_chars_in
                    self._session_file_baselines[bkey] = raw_bytes_in
            else:
                effective_bytes_in = raw_bytes_in
                effective_chars_in = safe_chars_in

            saved_bytes = max(0, effective_bytes_in - raw_bytes_out)

            tokens_in = effective_bytes_in // self.BYTES_PER_TOKEN
            tokens_out = raw_bytes_out // self.BYTES_PER_TOKEN
            saved_tokens = saved_bytes // self.BYTES_PER_TOKEN

            self._session_chars_in += effective_chars_in
            self._session_chars_out += safe_chars_out
            self._session_bytes_in += effective_bytes_in
            self._session_bytes_out += raw_bytes_out
            self._session_saved_bytes += saved_bytes
            self._session_calls += 1

            self._lifetime_chars_in += effective_chars_in
            self._lifetime_chars_out += safe_chars_out
            self._lifetime_bytes_in += effective_bytes_in
            self._lifetime_bytes_out += raw_bytes_out
            self._lifetime_saved_bytes += saved_bytes
            self._lifetime_calls += 1
            if blocked_loop:
                self._lifetime_blocked_loops += 1

            turn_saved_tokens = saved_tokens
            session_saved_tokens = self._session_saved_bytes // self.BYTES_PER_TOKEN
            self._lifetime_tokens_saved = self._lifetime_saved_bytes // self.BYTES_PER_TOKEN
            self._estimated_usd_saved = round(self._lifetime_tokens_saved * (3.00 / 1_000_000), 2)
            self._est_time_saved_seconds = calculate_est_time_saved_seconds(
                self._lifetime_tokens_saved, self._lifetime_blocked_loops
            )

            # Rolling list of last 15 events
            event = None
            if tool != "generic" or target or turn_saved_tokens > 0 or saved_bytes > 0:
                clean_target = sanitize_log_text(target)
                clean_tool = sanitize_log_text(tool)
                event = {
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "tool": clean_tool,
                    "target": clean_target[:80] if clean_target else "turn",
                    "bytes_in": effective_bytes_in,
                    "bytes_out": raw_bytes_out,
                    "saved_bytes": saved_bytes,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "saved_tokens": saved_tokens,
                    "tokens_saved": turn_saved_tokens,
                }
                self._recent_events.insert(0, event)
                self._recent_events = self._recent_events[:15]

            self._session_updated_at = datetime.now().isoformat()
            local_payload = self._save_lifetime_stats(cwd=cwd)
            self._update_global_stats(
                chars_in=effective_chars_in,
                chars_out=safe_chars_out,
                bytes_in=effective_bytes_in,
                bytes_out=raw_bytes_out,
                saved_bytes=saved_bytes,
                saved_tokens=saved_tokens,
                event_entry=event,
                local_payload=local_payload,
                blocked_loop=blocked_loop,
            )

            # Save lightweight state for HUD readers
            write_hud_state({
                "turn_saved_tokens": turn_saved_tokens,
                "session_saved_tokens": session_saved_tokens,
                "lifetime_saved_tokens": self._lifetime_tokens_saved,
                "estimated_usd_saved": self._estimated_usd_saved,
                "last_update": datetime.now().isoformat()
            }, cwd=cwd)

            if turn_saved_tokens > 0:
                receipt = f"🛡️ [TokenBouncer: Pruned | ~{turn_saved_tokens:,} tokens saved]"
            elif deduped_repeat:
                receipt = "🛡️ [TokenBouncer: Output Verified | baseline already counted this session]"
            else:
                receipt = "🛡️ [TokenBouncer: Output Verified]"

            return {
                "bytes_in": effective_bytes_in,
                "bytes_out": raw_bytes_out,
                "saved_bytes": saved_bytes,
                "deduplicated_repeat": deduped_repeat,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "saved_tokens": saved_tokens,
                "turn_saved_tokens": turn_saved_tokens,
                "session_saved_tokens": session_saved_tokens,
                "lifetime_saved_tokens": self._lifetime_tokens_saved,
                "session_bytes_in": self._session_bytes_in,
                "session_bytes_out": self._session_bytes_out,
                "session_saved_bytes": self._session_saved_bytes,
                "current_session": {
                    "tokens_saved": self._session_saved_bytes // self.BYTES_PER_TOKEN,
                    "calls": self._session_calls,
                    "session_id": self._session_id,
                    "updated_at": self._session_updated_at or datetime.now().isoformat(),
                    "file_baselines": dict(list(self._session_file_baselines.items())[-500:]),
                },
                "lifetime_bytes_in": self._lifetime_bytes_in,
                "lifetime_bytes_out": self._lifetime_bytes_out,
                "lifetime_saved_bytes": self._lifetime_saved_bytes,
                "estimated_usd_saved": self._estimated_usd_saved,
                "blocked_loops": self._lifetime_blocked_loops,
                "est_time_saved_seconds": self._est_time_saved_seconds,
                "session_calls": self._session_calls,
                "lifetime_calls": self._lifetime_calls,
                "recent_events": self._recent_events,
                "receipt": receipt,
            }

    def format_hud_pill(self, turn_saved_tokens: int = 0, strikes: int = 0) -> str:
        """Formats ANSI 1-line HUD pill for human terminal."""
        saved_str = f"~{turn_saved_tokens:,} tokens saved" if turn_saved_tokens > 0 else "verified"
        return (
            f"\033[1;36m🛡️ [TokenBouncer\033[0m | "
            f"\033[32m{saved_str}\033[0m | "
            f"\033[33m${self._estimated_usd_saved:,.2f} lifetime\033[0m | "
            f"\033[35mBreaker: {strikes}/3\033[0m\033[1;36m]\033[0m"
        )

    def reset_session(self, cwd: Optional[Union[str, Path]] = None) -> None:
        """Resets current session counters in memory and persists zeroed current_session if stats file exists."""
        with self._lock:
            self._session_chars_in = 0
            self._session_chars_out = 0
            self._session_bytes_in = 0
            self._session_bytes_out = 0
            self._session_saved_bytes = 0
            self._session_calls = 0
            self._session_file_baselines = {}
            self._session_id = uuid.uuid4().hex[:12]
            self._session_updated_at = datetime.now().isoformat()

            stats_path = _stats_path(cwd)
            if stats_path.exists():
                if self._loaded_stats_path != stats_path or self._lifetime_calls == 0:
                    self._load_lifetime_stats(cwd=cwd)
                self._save_lifetime_stats(cwd=cwd)

    def get_summary(self, cwd: Optional[Union[str, Path]] = None) -> str:
        """Returns session and lifetime summary."""
        with self._lock:
            stats_path = _stats_path(cwd)
            disk_data: Dict[str, Any] = {}
            if self._loaded_stats_path != stats_path:
                self._load_lifetime_stats(cwd=cwd)
            if stats_path.exists():
                try:
                    with open(stats_path, "r", encoding="utf-8") as f:
                        disk_data = json.load(f)
                    disk_calls = int(disk_data.get("calls", disk_data.get("lifetime_calls", 0)))
                    if disk_calls > self._lifetime_calls:
                        self._load_lifetime_stats(cwd=cwd)
                except Exception as exc:
                    logger.warning("Failed to check lifetime stats freshness from %s: %s", stats_path, exc)

            if self._session_calls > 0:
                session_saved_tokens = self._session_saved_bytes // self.BYTES_PER_TOKEN
                session_calls = self._session_calls
            else:
                disk_cs = disk_data.get("current_session") if isinstance(disk_data, dict) else None
                if isinstance(disk_cs, dict):
                    session_saved_tokens = int(disk_cs.get("tokens_saved", 0))
                    session_calls = int(disk_cs.get("calls", 0))
                else:
                    session_saved_tokens = 0
                    session_calls = 0

            return (
                f"🛡️ TokenBouncer Status:\n"
                f"• Session savings: ~{session_saved_tokens:,} tokens prevented across {session_calls} calls (per-file baseline deduplicated).\n"
                f"• Lifetime savings: ~{self._lifetime_tokens_saved:,} tokens prevented across {self._lifetime_calls} calls.\n"
                f"• Financial ROI: ~${self._estimated_usd_saved:,.2f} est. (@ $3/1M tokens) | ~{format_time_saved(self._est_time_saved_seconds)} est. wall-clock time saved (~2s/1k tokens + ~1m/blocked loop)."
            )

# Global singleton meter for server session
GLOBAL_METER = TokenMeter()
