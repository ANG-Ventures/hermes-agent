"""``tui_gateway/server.py`` redefines a few helpers that upstream owns in split siblings.

The redefinition wins (it runs after the siblings are bound), so an upstream fix to a sibling's body never
reaches production until it is ported into server.py. This canary pins the sibling bodies each override was
last read against. Red after a parity merge: port the sibling's change into the override in server.py, then
copy the printed digest here.
"""

import ast
import hashlib
from pathlib import Path

_TUI = Path(__file__).resolve().parents[2] / "tui_gateway"

_READ_AGAINST = {
    "agent_callbacks.py::_reset_session_agent": "2e54e1bf83552a8e",
    "compute_host_bridge.py::_compute_host_turn_frame": "5cd58bc0f6e52f43",
    "compute_host_bridge.py::_on_compute_host_turn_done": "deb88cb20ebc8c2e",
    "compute_host_bridge.py::_submit_prompt_to_compute_host": "c7e1a2e443abca68",
    "methods_slash.py::_mirror_slash_side_effects": "31f43bb02f054312",
    "model_switch.py::_sync_bot_capabilities": "0ef3a33ae1752c5d",
    "prompt_turn.py::_run_prompt_submit": "0cb6c1d0c60a5715",
    "rpc_dispatch.py::handle_request": "5d0df3882a3c43ec",
    "session_auto_continue.py::_enqueue_prompt": "a1b2b4f6bcd29956",
    "session_auto_continue.py::_handle_busy_submit": "4a7b225aa4f6d5ff",
    "session_auto_continue.py::_drain_queued_prompt": "66f1521473d6021c",
    "session_compression.py::_compress_session_history": "8332135042ca150b",
    "session_history.py::_history_to_messages": "141f9aa9cbfb2046",
    "session_history.py::_fail_inflight_turn": "3d0d8932b23079ed",
    "tool_progress.py::_on_tool_start": "42d971c7a390180c",
}


def _defs(path):
    body = ast.parse(path.read_text(encoding="utf-8")).body
    return {n.name: n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _overridden():
    server = _defs(_TUI / "server.py")
    # ast.unparse, not ast.dump: the dump's shape changes between Python versions.
    return {f"{path.name}::{name}": hashlib.sha256(ast.unparse(node).encode()).hexdigest()[:16]
            for path in sorted(_TUI.glob("*.py")) if path.name != "server.py"
            for name, node in _defs(path).items() if name in server}


def test_every_server_override_was_read_against_the_current_sibling_body():
    now = _overridden()
    assert now, "the scan found no override: server.py or the split siblings moved"
    changed = {k: v for k, v in now.items() if _READ_AGAINST.get(k) != v}
    assert not changed, f"sibling body changed (or a new override): port it into server.py, then record {changed}"
    assert not set(_READ_AGAINST) - set(now), "stale rows: these are no longer overridden"
