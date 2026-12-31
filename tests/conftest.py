import sys
from pathlib import Path
import pytest

ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


@pytest.fixture(autouse=True)
def isolate_user_environment(tmp_path, monkeypatch):
    """Isolate home, TokenBouncer state dirs, and in-memory meter state per test."""
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    tb_dir = tmp_path / ".tokenbouncer"
    tb_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("TOKENBOUNCER_DIR", str(tb_dir))
    monkeypatch.setenv("TOKENBOUNCER_ROOT", str(tmp_path))

    config_mod = sys.modules.get("tokenbouncer.config")
    if config_mod is not None and hasattr(config_mod, "reset_session_project_root"):
        config_mod.reset_session_project_root()

    meter_mod = sys.modules.get("tokenbouncer.meter")
    if meter_mod is not None and hasattr(meter_mod, "GLOBAL_METER"):
        meter = meter_mod.GLOBAL_METER
        with meter._lock:
            meter._session_chars_in = 0
            meter._session_chars_out = 0
            meter._session_bytes_in = 0
            meter._session_bytes_out = 0
            meter._session_saved_bytes = 0
            meter._session_calls = 0
            meter._loaded_stats_path = None
            meter._load_lifetime_stats()

    server_mod = sys.modules.get("tokenbouncer.server")
    if server_mod is not None and hasattr(server_mod, "_CONSUMED_POST_COMPACT_STATES"):
        server_mod._CONSUMED_POST_COMPACT_STATES.clear()

    yield

    config_mod = sys.modules.get("tokenbouncer.config")
    if config_mod is not None and hasattr(config_mod, "reset_session_project_root"):
        config_mod.reset_session_project_root()

    meter_mod = sys.modules.get("tokenbouncer.meter")
    if meter_mod is not None and hasattr(meter_mod, "GLOBAL_METER"):
        meter = meter_mod.GLOBAL_METER
        with meter._lock:
            meter._session_chars_in = 0
            meter._session_chars_out = 0
            meter._session_bytes_in = 0
            meter._session_bytes_out = 0
            meter._session_saved_bytes = 0
            meter._session_calls = 0
            meter._loaded_stats_path = None

    server_mod = sys.modules.get("tokenbouncer.server")
    if server_mod is not None and hasattr(server_mod, "_CONSUMED_POST_COMPACT_STATES"):
        server_mod._CONSUMED_POST_COMPACT_STATES.clear()
