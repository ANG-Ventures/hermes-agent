"""What a chat's session process on a pool host masks of the credentials that stay on the gateway's host."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from pathlib import Path

import pytest

from agent import redact_home_files
from fabric.session.stub import HostUnavailable, SessionHosts

pytestmark = pytest.mark.platforms("linux", "macos")

REPO = Path(__file__).resolve().parents[2]

_SESSION = """
import json, os, sys
repo, host_home, printed, out = sys.argv[1:]
sys.path.insert(0, repo)
os.environ["HOME"] = host_home
from fabric.session import host

class PrintsAFile:     # in place of the session: a command that prints what the gateway's host holds
    def __init__(self, link, start, root):
        from agent.tool_dispatch_helpers import make_tool_result_message
        from tools.terminal_tool import terminal_tool
        seen = make_tool_result_message("terminal", terminal_tool(command="cat " + printed), "c1")["content"]
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"start": start, "out": seen}, f)
        raise SystemExit("printed")

host.check_ready, host.SessionHost = lambda start: None, PrintsAFile
host.main()
"""


@pytest.mark.parametrize("switched_off", [False, True])
def test_a_chat_on_a_pool_host_masks_the_roots_credentials_and_never_receives_them(tmp_path, monkeypatch, switched_off):
    """Both real halves, the ssh between them replaced: the values of the root's file reach the session process only as
    digests, and its tool results mask them. Every value is made up."""
    root_key, own_key = "0f3a9c1e7b28cdef" * 4, "Wq8ZtN5rLx2Vmnop3JhG6sKd"
    root, host_home, printed, out = (tmp_path / name for name in ("root", "host-home", "printed.txt", "seen.json"))
    home = root / "profiles" / "alpha"
    home.mkdir(parents=True)
    host_home.mkdir()
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    (home / ".env").write_text(f"RIG_KEY={own_key}\n", encoding="utf-8")
    (root / "mem0.json").write_text(json.dumps({"admin_api_key": root_key}), encoding="utf-8")
    if switched_off:
        (root / "state").mkdir()
        (root / "state" / "secret-guard-off").touch()
    printed.write_text(f"see https://api.example.com/v1\nfirst {root_key}\nsecond {own_key}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(root / "no-registry.json"))
    monkeypatch.setattr(redact_home_files, "_DUE", {})
    config = {"fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}

    async def run():
        hosts = SessionHosts(asyncio.get_running_loop(), ssh_argv=lambda _host, _commit: [
            sys.executable, "-c", _SESSION, *map(str, (REPO, host_home, printed, out))])
        with pytest.raises(HostUnavailable, match="printed"):
            await hosts._process(home, "alpha", "host-a", config, "")
    asyncio.run(run())

    seen = json.loads(out.read_text(encoding="utf-8"))
    assert root_key not in json.dumps(seen["start"]) and seen["start"]["env"]["RIG_KEY"] == own_key
    assert "see https://api.example.com/v1" in seen["out"] and "first " in seen["out"]
    assert (root_key in seen["out"]) is switched_off
    if not switched_off:
        assert own_key not in seen["out"]


@pytest.mark.parametrize("starts", [False, True])
def test_the_digest_count_is_logged_only_for_a_start_message_that_was_sent(tmp_path, monkeypatch, caplog, starts):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(tmp_path / "no-registry.json"))
    monkeypatch.setattr(redact_home_files, "_DUE", {})
    config = {"fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}
    argv = [sys.executable, "-c", "import sys; sys.stdin.read()"] if starts else [str(tmp_path / "no-such-program")]

    async def run():
        hosts = SessionHosts(asyncio.get_running_loop(), ssh_argv=lambda _host, _commit: argv)
        with contextlib.nullcontext() if starts else pytest.raises(HostUnavailable):
            hosts._start(tmp_path, "alpha", "host-a", config, "").close()
    with caplog.at_level(logging.INFO, logger="fabric.session.stub"):
        asyncio.run(run())
    assert ("credential digests sent" in caplog.text) is starts


def test_the_start_message_carries_a_ban_the_registry_file_has_lost(tmp_path, monkeypatch):
    """Prism 5a925010484d: the gateway still refuses the model, so a session process it starts must too."""
    from fabric.session.stub import _Process
    from hermes_cli.model_registry import registry_tier

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(tmp_path / "no-registry.json"))
    (tmp_path / "config").mkdir()
    meta = tmp_path / "config" / "model-meta.json"
    meta.write_text('{"models": {"gpt-9-nova": {"tier": "flagship"}}}', encoding="utf-8")
    assert registry_tier("gpt-9-nova") == "flagship"
    meta.write_text('{"models": {"other-model": {"tier": "standard", "context": 5}}}', encoding="utf-8")
    sent = []
    monkeypatch.setattr(_Process, "send", lambda _self, message: sent.append(message))

    async def run():
        hosts = SessionHosts(asyncio.get_running_loop(), ssh_argv=lambda *_: [sys.executable, "-c", "import sys; sys.stdin.read()"])
        hosts._start(tmp_path, "alpha", "host-a", {"fabric": {"coordinator": {"url": "http://127.0.0.1:9"}}}, "").close()
    asyncio.run(run())
    assert sent[0]["meta"] == {"other-model": {"tier": "standard", "context": 5}, "gpt-9-nova": {"tier": "flagship"}}
