import asyncio
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure tokenbouncer package directory is importable
ROOT_DIR = Path(__file__).resolve().parent.parent
TB_DIR = ROOT_DIR / "tokenbouncer"
if str(TB_DIR) not in sys.path:
    sys.path.insert(0, str(TB_DIR))

from tokenbouncer import cli_interceptor  # noqa: E402
from tokenbouncer import server  # noqa: E402
from tokenbouncer.state_db import StateDB, _DEFAULT_SESSION_ID  # noqa: E402


# ---------------------------------------------------------------------------
# 1. "Rubber" Pydantic Validation & peek_target lines support
# ---------------------------------------------------------------------------

def test_peek_lines_input_coercion():
    assert server.PeekLinesInput(lines="10-25").lines == [10, 25]
    assert server.PeekLinesInput(lines=" 10 - 25 ").lines == [10, 25]
    assert server.PeekLinesInput(lines="10").lines == [10, 10]
    assert server.PeekLinesInput(lines=10).lines == [10, 10]
    assert server.PeekLinesInput(lines=[10, 25]).lines == [10, 25]
    assert server.PeekLinesInput(lines=[10]).lines == [10, 10]
    # Multi-slice coercion
    assert server.PeekLinesInput(lines=[[10, 25], [30, 40]]).lines == [[10, 25], [30, 40]]
    assert server.PeekLinesInput(lines="10-25, 30-40").lines == [[10, 25], [30, 40]]
    assert server.PeekLinesInput(lines=None).lines is None
    assert server.PeekLinesInput(lines="").lines is None
    assert server.PeekLinesInput(lines="   ").lines is None
    assert server.PeekLinesInput(lines=[]).lines is None

    with pytest.raises(ValueError):
        server.PeekLinesInput(lines="abc-def")

    with pytest.raises(ValueError):
        server.PeekLinesInput(lines=True)


def test_bouncer_peek_and_peek_target_list_lines(tmp_path):
    sample = tmp_path / "sample.txt"
    sample.write_text("\n".join(f"line {i}" for i in range(1, 31)), encoding="utf-8")

    # Direct peek_target with List[int], int, and str
    out_list = cli_interceptor.peek_target(str(sample), lines=[10, 12])
    assert "10: line 10" in out_list
    assert "12: line 12" in out_list
    assert "13: line 13" not in out_list

    out_int = cli_interceptor.peek_target(str(sample), lines=5)
    assert "5: line 5" in out_int
    assert "6: line 6" not in out_int

    out_str = cli_interceptor.peek_target(str(sample), lines="2-3")
    assert "2: line 2" in out_str
    assert "3: line 3" in out_str

    # Multi-slice test with List[List[int]]
    out_multi = cli_interceptor.peek_target(str(sample), lines=[[2, 4], [8, 10]])
    assert "--- [Slice 1: lines 2-4] ---" in out_multi
    assert "2: line 2" in out_multi
    assert "4: line 4" in out_multi
    assert "--- [Slice 2: lines 8-10] ---" in out_multi
    assert "8: line 8" in out_multi
    assert "10: line 10" in out_multi
    assert "5: line 5" not in out_multi

    # Via bouncer_peek tool function
    out_tool = server.bouncer_peek(
        target=str(sample),
        lines=[15, 16],
        session_id=f"test-rubber-lines-{uuid.uuid4().hex[:6]}",
        subagent=True,
    )
    assert "15: line 15" in out_tool
    assert "16: line 16" in out_tool
    assert "17: line 17" not in out_tool


# ---------------------------------------------------------------------------
# 2. Auto-Session Generation (no hardcoded "main")
# ---------------------------------------------------------------------------

def test_state_db_auto_session_fallback(tmp_path):
    db_file = tmp_path / "test_state.db"
    db = StateDB(db_path=str(db_file))

    assert _DEFAULT_SESSION_ID.startswith("session-")
    assert _DEFAULT_SESSION_ID != "main"

    turns, tokens = db.record_tool_turn(estimated_tokens=500)
    assert turns == 1
    assert tokens == 500

    stats = db.get_session_stats()
    assert stats["turn_count"] == 1
    assert stats["estimated_tokens"] == 500

    # Explicit "main" should remain untouched
    main_stats = db.get_session_stats(session_id="main")
    assert main_stats["turn_count"] == 0


def test_server_auto_session_generation(monkeypatch, tmp_path):
    db_file = tmp_path / "server_state.db"
    test_db = StateDB(db_path=str(db_file))
    monkeypatch.setattr(server, "GLOBAL_STATE_DB", test_db)
    monkeypatch.setattr(server, "_consume_post_compact_state", lambda: "")

    assert server._INSTANCE_SESSION_ID.startswith("session-")
    assert server._INSTANCE_SESSION_ID != "main"

    blocked, _, eff_session, *_ = server._check_and_record_turn(session_id=None, subagent=False)
    assert not blocked
    assert eff_session == server._INSTANCE_SESSION_ID

    # v3 non-blocking: subagent without explicit session_id falls back cleanly without blocking
    blocked_sub_no_id, reason_no_id, eff_sub_no_id, *_ = server._check_and_record_turn(session_id=None, subagent=True)
    assert not blocked_sub_no_id
    assert reason_no_id == ""
    assert eff_sub_no_id == f"subagent:{server._INSTANCE_SESSION_ID}"

    # "main", "default", and "" are accepted without rejection
    for raw_id, expected in [
        ("main", "main"),
        ("default", "default"),
        ("", server._INSTANCE_SESSION_ID),
    ]:
        b, r, eff, *_ = server._check_and_record_turn(session_id=raw_id, subagent=False)
        assert not b
        assert r == ""
        assert eff == expected

    # Subagent with explicit session_id namespaces under subagent:<id>
    blocked_sub_ok, _, eff_sub_ok, *_ = server._check_and_record_turn(session_id="sub_test_123", subagent=True)
    assert not blocked_sub_ok
    assert eff_sub_ok == "subagent:sub_test_123"

    # Calling past 12/30 turns never triggers a hard stop in v3
    for _ in range(35):
        b_main, _, _, _, warn_main = server._check_and_record_turn(session_id="main", subagent=False)
        b_sub, _, _, _, warn_sub = server._check_and_record_turn(session_id="sub_test_123", subagent=True)
        assert not b_main
        assert not b_sub
        assert warn_main == ""
        assert warn_sub == ""


# ---------------------------------------------------------------------------
# 3. Direct argv splitting & shell=False execution (no PowerShell wrapping)
# ---------------------------------------------------------------------------

def test_split_command_to_argv_windows(monkeypatch):
    monkeypatch.setattr(cli_interceptor.os, "name", "nt")

    assert cli_interceptor._split_command_to_argv('pytest -q -k "my test"') == [
        "pytest",
        "-q",
        "-k",
        "my test",
    ]
    assert cli_interceptor._split_command_to_argv("python -c 'print(1)'") == [
        "python",
        "-c",
        "print(1)",
    ]
    assert cli_interceptor._split_command_to_argv(["pytest", "-q"]) == ["pytest", "-q"]
    assert cli_interceptor._split_command_to_argv("   ") == []


def test_split_command_to_argv_posix(monkeypatch):
    monkeypatch.setattr(cli_interceptor.os, "name", "posix")

    assert cli_interceptor._split_command_to_argv('pytest -q -k "my test"') == [
        "pytest",
        "-q",
        "-k",
        "my test",
    ]
    assert cli_interceptor._split_command_to_argv(("echo", "hello")) == ["echo", "hello"]


def test_run_command_pruned_shell_false_no_powershell_wrap(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(cli_interceptor, "is_tokenbouncer_disabled", lambda _cmd: False)
    monkeypatch.setattr(cli_interceptor.shutil, "which", lambda exe: exe)
    import tokenbouncer.state_db as state_db_mod
    monkeypatch.setattr(state_db_mod, "compute_working_tree_fingerprint", lambda cwd=None: "")

    mock_proc = MagicMock()
    mock_proc.stdout = "all good\n"
    mock_proc.stderr = ""
    mock_proc.returncode = 0

    with patch.object(cli_interceptor.subprocess, "run", return_value=mock_proc) as mock_run:
        out, exit_code = cli_interceptor.run_command_pruned(
            "echo hello",
            cwd=str(tmp_path),
            session_id="test-shell-false",
        )

    assert exit_code == 0
    assert isinstance(out, str)
    mock_run.assert_called_once()
    call_args, call_kwargs = mock_run.call_args
    assert call_args[0] == ["echo", "hello"]
    assert call_kwargs["shell"] is False
    assert "powershell" not in str(call_args[0]).lower()
    assert "Auto-wrapped" not in out


# ---------------------------------------------------------------------------
# 4. FastMCP list_tools() schema & docstring verification
# ---------------------------------------------------------------------------

def test_fastmcp_list_tools_schemas_and_docstrings():
    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}

    assert set(by_name.keys()) == {"bouncer_run", "bouncer_scout", "bouncer_peek"}

    scout_doc = by_name["bouncer_scout"].description or ""
    assert "bouncer_scout" in scout_doc
    assert "bouncer_peek" in scout_doc
    assert "parallel" in scout_doc.lower()
    assert "flashrank" not in scout_doc.lower()

    peek_tool = by_name["bouncer_peek"]
    peek_doc = peek_tool.description or ""
    assert "bouncer_scout" in peek_doc
    assert "parallel" in peek_doc.lower()
    assert "[10, 25]" in peek_doc

    # Verify lines schema is clean (array of integers or null)
    tool_schema = (
        getattr(peek_tool, "input_schema", None)
        or getattr(peek_tool, "inputSchema", None)
        or getattr(peek_tool, "parameters", None)
    )
    assert tool_schema is not None
    lines_schema = tool_schema["properties"]["lines"]
    assert lines_schema is not None
    assert {"items": {"type": "integer"}, "type": "array"} in lines_schema["anyOf"]
    assert {"type": "null"} in lines_schema["anyOf"]
