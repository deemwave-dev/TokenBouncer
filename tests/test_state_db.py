"""
Unit tests for Sprint 1:
- StateDB SQLite synchronization & WAL mode
- Lossless CCR content-addressed log storage & 50-file ring buffer
- Peter Barnett 3-Strike Velocity Circuit Breaker & Auto-Reset
- Bounded dual-purpose bouncer_peek (120-line cap)
"""

import os
import sys
import pytest

# Add parent directory to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tokenbouncer.state_db import StateDB
from tokenbouncer.cli_interceptor import run_command_pruned, peek_target

def test_state_db_turn_counter(tmp_path):
    db_file = str(tmp_path / "test_state.db")
    sdb = StateDB(db_file)
    
    assert sdb.get_current_turn() == 1
    assert sdb.increment_turn() == 2
    assert sdb.get_current_turn() == 2
    assert sdb.increment_turn() == 3

def test_state_db_session_reads(tmp_path):
    db_file = str(tmp_path / "test_state.db")
    sdb = StateDB(db_file)
    
    test_file = str(tmp_path / "test.py")
    sdb.record_read(test_file, mtime=100.0, sha256="abc123", exports="def hello()")
    
    read_info = sdb.get_read(test_file)
    assert read_info is not None
    assert read_info["sha256"] == "abc123"
    assert read_info["exports"] == "def hello()"
    
    # Test clear_reads (PreCompact)
    sdb.clear_reads()
    assert sdb.get_read(test_file) is None

def test_normalize_error():
    err_raw = "AssertionError at 0x7ffd98b3c000 in 1.42s on 2026-10-20T09:15:00 [pid 12345]"
    err_norm = StateDB.normalize_error(err_raw)
    assert "<HEX>" in err_norm
    assert "<DUR>" in err_norm
    assert "<TS>" in err_norm
    assert "<PID>" in err_norm

def test_circuit_breaker_3_strikes(tmp_path):
    import uuid
    unique_id = uuid.uuid4().hex[:8]
    cmd = f"python -c 'import nonexistent_mod_xyz_{unique_id}'"
    
    # 1st run
    res1, rc1 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert rc1 == 1
    assert "❌ [Command Failed: exit 1]" in res1
    assert "[Cached: #" in res1
    
    # 2nd run
    res2, rc2 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert rc2 == 1
    assert "❌ [Command Failed: exit 1]" in res2
    
    # 3rd run -> Trips circuit breaker!
    res3, rc3 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert rc3 != 0
    assert "🚨 [CIRCUIT BREAKER" in res3
    assert "Command blocked on Strike 3" in res3

    # Extract hash
    import re
    m = re.search(r'#([0-9a-fA-F]{8})', res3)
    assert m is not None
    hash_id = m.group(1)
    
    # Now call bouncer_peek on this hash -> should reset strikes
    peek_res = peek_target(f"#{hash_id}", cwd=str(tmp_path))
    assert f"Log Cache #{hash_id}" in peek_res
    assert unique_id in peek_res

    # 4th run after peek -> circuit breaker should NOT trip!
    res4, rc4 = run_command_pruned(cmd, cwd=str(tmp_path))
    assert rc4 == 1
    assert "❌ [Command Failed: exit 1]" in res4
    assert "🚨 [CIRCUIT BREAKER" not in res4

def test_peek_file_line_ranges(tmp_path):
    test_f = tmp_path / "sample.py"
    content = "\n".join([f"line_{i}" for i in range(1, 201)])
    test_f.write_text(content, encoding="utf-8")
    
    # Peek specific range
    res = peek_target(str(test_f), lines="10-15")
    assert "10: line_10" in res
    assert "15: line_15" in res
    assert "16: line_16" not in res
    
    # Peek with 120-line cap
    res_large = peek_target(str(test_f), lines="1-200")
    assert "Showing 120 of 200 lines" in res_large

    # Multi-slice peek
    res_multi = peek_target(str(test_f), lines=[[5, 8], [20, 22]])
    assert "--- [Slice 1: lines 5-8] ---" in res_multi
    assert "5: line_5" in res_multi
    assert "8: line_8" in res_multi
    assert "--- [Slice 2: lines 20-22] ---" in res_multi
    assert "20: line_20" in res_multi
    assert "22: line_22" in res_multi
    assert "10: line_10" not in res_multi

def test_nonblocking_record_tool_turn_telemetry(tmp_path):
    db_file = str(tmp_path / "test_telemetry.db")
    sdb = StateDB(db_file)

    session_main = "main_session_test"
    for i in range(1, 36):
        turns, tokens = sdb.record_tool_turn(session_main, estimated_tokens=1000)
        assert turns == i
        assert tokens == i * 1000

    stats = sdb.get_session_stats(session_main)
    assert stats["turn_count"] == 35
    assert stats["estimated_tokens"] == 35000
    assert stats["hard_stop_tripped"] == 0

    # Subagent telemetry stays isolated from main session
    sub_session = "subagent:sub_android_ui"
    sub_turns, sub_tokens = sdb.record_tool_turn(sub_session, estimated_tokens=500)
    assert sub_turns == 1
    assert sub_tokens == 500

    sdb.reset_turn_count(session_main)
    assert sdb.get_session_stats(session_main)["turn_count"] == 0
    assert sdb.get_session_stats(sub_session)["turn_count"] == 1


def test_import_tokenbouncer_no_dot_tokenbouncer_dir(tmp_path):
    import subprocess
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    fresh_ws = tmp_path / "fresh_ws"
    fresh_ws.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["TOKENBOUNCER_DIR"] = str(fresh_ws / ".tokenbouncer")
    env["TOKENBOUNCER_ROOT"] = str(fresh_ws)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = repo_root + (os.pathsep + existing_pp if existing_pp else "")

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import tokenbouncer; import tokenbouncer.state_db; import tokenbouncer.cli_interceptor",
        ],
        cwd=str(fresh_ws),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    assert not (fresh_ws / ".tokenbouncer").exists()

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
