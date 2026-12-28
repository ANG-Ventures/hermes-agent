"""What a kanban worker's loop on a pool host masks of the credentials that stay on the board's host."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent import redact_home_files
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli.test_kanban_loop_host import attach_argv, card
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home

pytestmark = pytest.mark.platforms("linux", "macos")

REPO = Path(__file__).resolve().parents[2]

_LEAK_LOOP = """
import json, os, sys, types
sys.path.insert(0, @REPO@)
os.environ["HOME"] = @HOME@
import hermes_cli
from hermes_cli import kanban_loop_remote as r

def loop():     # in place of the agent: a command that prints what the board's host holds
    from agent.tool_dispatch_helpers import make_tool_result_message
    from tools.terminal_tool import terminal_tool
    out = make_tool_result_message("terminal", terminal_tool(command="cat " + @PRINTED@), "c1")["content"]
    with open(@OUT@, "w", encoding="utf-8") as f:
        json.dump({"start": start, "out": out}, f)

def read_start(self, _real=r.Spool.read_start):
    global start
    start = _real(self)
    return start

r.Spool.read_start, r.check_ready = read_start, lambda start: None
hermes_cli.main = types.SimpleNamespace(main=loop)
r.main()
"""


def test_a_host_loop_masks_the_roots_credentials_and_never_receives_them(card, home, tmp_path, monkeypatch):  # health: allow F811 -- pytest fixtures
    """The leak of 2026-12-26 (t_8e0008fd), both real halves: the loop prints a file of the board's host, whose values it
    was sent only as digests. Every value is made up."""
    root_key, own_key, weak = "0f3a9c1e7b28cdef" * 4, "Wq8ZtN5rLx2Vmnop3JhG6sKd", "only-lower-case-words"
    plain_named = "Hy6TgB4nUj8mnopLp9QaZ3wR"     # the root's, and the profile's under a name that says nothing
    (home / "mem0.json").write_text(json.dumps({"admin_api_key": root_key, "other_api_key": weak,
                                                 "service_api_key": plain_named}), encoding="utf-8")
    (home / "profiles" / "alpha" / ".env").write_text(f"RIG_KEY={own_key}\nAPP_SETTING={plain_named}\n", encoding="utf-8")
    printed, out, script = tmp_path / "printed.txt", tmp_path / "seen.json", tmp_path / "loop.py"
    printed.write_text(f"first {root_key}\nsecond {own_key}\nthird {weak}\nfourth {plain_named}\n", encoding="utf-8")
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    for name, value in {"REPO": REPO, "HOME": host_home, "PRINTED": printed, "OUT": out}.items():
        script.write_text((script.read_text(encoding="utf-8") if script.exists() else _LEAK_LOOP)
                          .replace(f"@{name}@", repr(str(value))), encoding="utf-8")
    monkeypatch.setattr(stub_mod, "ssh_argv", lambda *a: attach_argv(script, host_home))
    monkeypatch.setattr(sys, "argv", ["stub"])
    monkeypatch.setattr(redact_home_files, "_RECHECK_S", 0.0)      # this process looked at the home before they were written
    monkeypatch.setattr(redact_home_files, "_DUE", {})
    assert stub_mod.main() == 0
    seen = json.loads(out.read_text(encoding="utf-8"))
    assert "first " in seen["out"] and root_key not in seen["out"] and own_key not in seen["out"]
    assert "fourth " in seen["out"] and plain_named not in seen["out"]
    start = json.dumps(seen["start"])
    assert root_key not in start and weak not in start and seen["start"]["env"]["RIG_KEY"] == own_key
    assert {size: len(digests) for size, digests in seen["start"]["masks"]["sizes"].items()} == {
        str(len(root_key)): 1, str(len(own_key)): 2}
