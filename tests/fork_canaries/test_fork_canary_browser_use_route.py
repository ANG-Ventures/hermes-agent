"""Fork canary: after a native navigation, vault fills leave the old Browser Use tab alone (audit L12).

Surface: ``tools/browser_tool.py::browser_navigate`` (upstream's file) calling
``browser_use_target.retire_route`` (fork-only). Without it the task keeps its earlier Browser Use route, and a
login fill runs in the tab the agent has already left.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from tests.tools._browser_use_daemon_fake import FakeDaemon, install
from tools import browser_tool, browser_use_target
from browser import supervisor as browser_supervisor
from tools import browser_use_cli as bu
from tools import browser_vault_tool as vault

_LOGIN = "https://login.example.com"


def test_vault_fill_after_navigate_never_touches_the_old_tab(monkeypatch):
    """RED-PROVABLE: drop ``retire_route(effective_task_id)`` from ``browser_navigate``: the fill evaluates in
    ``old-tab`` (the password reaches a page the agent left)."""
    task, touched = "canary-task", []
    monkeypatch.setattr(browser_use_target, "_routes", {})
    monkeypatch.setattr(bu, "is_browser_use_cli_mode", lambda: True)
    monkeypatch.setattr("tools.browser_tool_cdp._resolve_cdp_override", lambda url: url)
    install(monkeypatch, browser_use_target, FakeDaemon(target="old-tab"))

    def evaluate(expression, **kw):
        touched.append(kw["target_id"])
        return {"ok": True, "result": f"{_LOGIN}/"}

    monkeypatch.setattr(browser_supervisor.SUPERVISOR_REGISTRY, "get_or_start",
                        lambda **kw: SimpleNamespace(evaluate_runtime=evaluate))
    meta = SimpleNamespace(kind="login", origin=_LOGIN, allowed_origins=[], fill_supported=True)
    backend = SimpleNamespace(needs_unlock=False, get_meta=lambda h: meta, resolve_password=lambda *a: "synthetic")
    monkeypatch.setattr("agent.vault_backends.backend_for_handle", lambda h: backend)
    browser_use_target.record_route(task, {"BU_CDP_WS": "ws://browser/1", "BU_NAME": "named"})

    # The page opens in the native browser; only the browser process is replaced.
    monkeypatch.setattr(browser_tool, "_active_sessions", {})
    monkeypatch.setattr(browser_tool, "_last_active_session_key", {})
    monkeypatch.setattr(browser_tool, "_is_camofox_mode", lambda: False)
    monkeypatch.setattr(browser_tool, "_url_policy_error", lambda url, **kw: None)
    monkeypatch.setattr(browser_tool, "_maybe_start_recording", lambda key: None)
    monkeypatch.setattr(browser_tool._session, "_get_session_info", lambda key: {"session_name": key, "features": {}})
    monkeypatch.setattr(browser_tool._session, "_run_browser_command", lambda key, cmd, args, **kw: {
        "success": True, "data": {"url": "https://other.example.com/", "title": "Other", "snapshot": "", "refs": {}}})
    opened = json.loads(browser_tool.browser_navigate("https://other.example.com/", task_id=task))
    assert opened["success"] is True, opened

    result = json.loads(vault._handle_vault_fill({"handle": "synthetic"}, task_id=task))
    assert touched == [], "the vault wrote to the tab the agent had left"
    assert result["success"] is False and "browser_exec" in result["error"], result
