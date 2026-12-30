"""``browser.named_browsers``: each chat stays on the local browser it chose by name, and nothing stands in for it.

Real registry dispatch against fake DevTools endpoints; only the agent-browser spawn and the CDP supervisor are faked.
"""
from __future__ import annotations

import base64
import contextvars
import http.server
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import inline_tool_executors
from agent.aux_accounting import set_blackbox_turn
from agent.delegation_context import delegated_child_context
from browser import named
from browser.supervisor import SUPERVISOR_REGISTRY
from gateway.session_context import set_session_vars
from hermes_constants import get_hermes_home
from tools import browser_tool as bt, browser_tool_cdp, browser_tool_lifecycle, browser_tool_session as bts
from tools import browser_cdp_tool, browser_dialog_tool, browser_lease, browser_use_cli, browser_use_target
from tools import browser_url_policy, browser_vault_tool, rail_preflight, vision_tools
from tools.registry import registry

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
PAGE = "https://93.184.216.34/"  # an address literal: the URL guard needs no DNS


class DevTools:
    """One browser's ``/json/version``; ``restart`` gives it a new browser id, as Chrome does."""

    def __init__(self):
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"webSocketDebuggerUrl": outer.ws}).encode())

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.restart("1")
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def restart(self, browser_id: str) -> None:
        self.ws = f"ws://127.0.0.1:{self.port}/devtools/browser/{browser_id}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _configure(browser: dict) -> None:
    (get_hermes_home() / "config.yaml").write_text(json.dumps({"browser": browser}), encoding="utf-8")


@pytest.fixture
def rig(monkeypatch):
    """``commands``: (task id, command, ``--cdp`` target or None) of every agent-browser start."""
    commands: list = []
    supervised: list = []

    def spawn(task_id, _session, argv, command, *_a, **_k):
        commands.append((task_id, command, argv[argv.index("--cdp") + 1] if "--cdp" in argv else None))
        return {"success": True, "data": {"url": PAGE, "title": "t", "snapshot": "- x", "refs": {"e1": {}}}}

    monkeypatch.setattr(bts, "_spawn_and_collect", spawn)
    monkeypatch.setattr(bts, "_browser_command_preflight", lambda: {"browser_cmd": "agent-browser"})
    monkeypatch.setattr(bts, "_browser_daemon_absent", lambda _session: False)
    monkeypatch.setattr(browser_tool_lifecycle, "_start_browser_cleanup_thread", lambda: None)
    monkeypatch.setattr(SUPERVISOR_REGISTRY, "get_or_start", lambda **kw: supervised.append((kw["task_id"], kw["cdp_url"])))
    monkeypatch.setattr(bt, "_active_sessions", {})
    monkeypatch.setattr(bt, "_last_active_session_key", {})
    browsers = {"work": DevTools(), "shop": DevTools()}
    _configure({"named_browsers": {name: b.url for name, b in browsers.items()}, "cloud_provider": "local"})
    yield SimpleNamespace(commands=commands, supervised=supervised, **browsers)
    for browser in browsers.values():
        browser.close()


def _call(chat: str, tool: str, *, child: str = "", turn: str = "", **args) -> dict:
    def run():
        set_session_vars(session_key=chat, session_id=f"sid-{chat}")
        set_blackbox_turn(object(), turn)
        if child:
            with delegated_child_context(child):
                return registry.dispatch(tool, args, task_id=child)
        return registry.dispatch(tool, args, task_id=f"sid-{chat}")
    out = contextvars.Context().run(run)
    return out if isinstance(out, dict) else json.loads(out)  # a native screenshot is an envelope, not text


def _targets(rig, chat: str) -> set:
    return {cdp for task, _command, cdp in rig.commands if task == f"sid-{chat}"}


def test_two_concurrent_chats_stay_on_their_own_browser(rig):
    both = threading.Barrier(2, timeout=30)
    results: dict = {}

    def chat(key: str, name: str) -> None:
        both.wait()
        results[key] = [_call(key, "browser_navigate", url=PAGE, browser=name)]
        for tool, args in (("browser_click", {"ref": "@e1"}), ("browser_navigate", {"url": PAGE}), ("browser_snapshot", {})):
            both.wait()  # both chats have chosen before either calls again without a name
            results[key].append(_call(key, tool, **args))

    threads = [threading.Thread(target=chat, args=pair) for pair in (("A", "work"), ("B", "shop"))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert all(r["success"] for r in results["A"] + results["B"]), results
    assert _targets(rig, "A") == {rig.work.ws} and _targets(rig, "B") == {rig.shop.ws}
    assert (results["A"][2]["browser"], results["B"][2]["browser"]) == ("work", "shop")
    # The vault types only over this supervisor: it must be on the chat's own browser.
    assert set(rig.supervised) == {("sid-A", rig.work.ws), ("sid-B", rig.shop.ws)}


def test_unknown_name_is_an_error_naming_it(rig):
    out = _call("A", "browser_navigate", url=PAGE, browser="wrok")
    assert out["success"] is False and "'wrok'" in out["error"] and "shop, work" in out["error"]
    assert rig.commands == []


@pytest.mark.parametrize("tool,args", [
    ("browser_navigate", {"url": PAGE}), ("browser_navigate", {"url": PAGE, "browser": "work"}),
    ("browser_click", {"ref": "@e1"}), ("browser_snapshot", {}),
    ("browser_vault_fill", {"handle": "h"}), ("browser_vault_enter_code", {}), ("browser_cdp", {"method": "Browser.getVersion"}),
])
def test_closed_browser_is_an_error_naming_it_for_every_tool(rig, tool, args):
    assert _call("A", "browser_navigate", url=PAGE, browser="work")["success"]
    rig.commands.clear()
    rig.work.close()
    out = _call("A", tool, **args)
    assert "'work' is closed" in out["error"] and not out.get("success")
    assert rig.commands == []
    assert _call("B", "browser_navigate", url=PAGE, browser="shop")["success"]


def test_browser_exec_route_is_refused_on_a_closed_browser(rig):
    _call("A", "browser_navigate", url=PAGE, browser="work")

    def route() -> tuple:
        set_session_vars(session_key="A", session_id="sid-A")
        env: dict = {}
        return browser_use_cli._resolve_backend_cdp(env, "sid-A"), env
    assert contextvars.Context().run(route) == (None, {"BU_CDP_WS": rig.work.ws})
    rig.work.close()
    error, env = contextvars.Context().run(route)
    assert "'work' is closed" in error and env == {}


def test_choosing_a_closed_browser_leaves_the_previous_account(rig):
    """The model asked for ``shop``; its next call without a name must not act on ``work``."""
    _call("A", "browser_navigate", url=PAGE, browser="work")
    rig.shop.close()
    assert "'shop' is closed" in _call("A", "browser_navigate", url=PAGE, browser="shop")["error"]
    assert "'shop' is closed" in _call("A", "browser_click", ref="@e1")["error"]


def test_browser_that_closes_after_the_check_never_falls_back(rig, monkeypatch):
    _call("A", "browser_navigate", url=PAGE, browser="work")
    browser_tool_lifecycle.cleanup_browser("sid-A")
    rig.commands.clear()
    rig.work.close()
    monkeypatch.setattr(rail_preflight, "browser_rail_error", lambda *_a, **_k: None)
    assert "'work' is closed" in str(_call("A", "browser_snapshot"))
    assert rig.commands == []


def test_choice_survives_a_process_restart_and_follows_a_restarted_browser(rig):
    _call("A", "browser_navigate", url=PAGE, browser="work")
    rig.work.restart("2")
    rig.commands.clear()
    assert _call("A", "browser_navigate", url=PAGE)["browser"] == "work"
    assert [c for c in rig.commands if c[1] == "open"] == [("sid-A", "open", rig.work.ws)]
    bt._active_sessions.clear()  # a new process has no sessions; the choice is on disk
    assert _call("A", "browser_navigate", url=PAGE)["browser"] == "work"


def test_switching_and_returning_to_the_ordinary_browser(rig):
    for name, target in (("work", rig.work.ws), ("shop", rig.shop.ws), ("default", None)):
        rig.commands.clear()
        assert _call("A", "browser_navigate", url=PAGE, browser=name)["success"]
        assert [cdp for _task, command, cdp in rig.commands if command == "open"] == [target]


def test_subagent_starts_on_the_chats_browser_and_cannot_move_it(rig):
    _call("A", "browser_navigate", url=PAGE, browser="work")
    assert _call("A", "browser_navigate", child="kid", url=PAGE)["browser"] == "work"
    assert _call("A", "browser_navigate", child="kid", url=PAGE, browser="shop")["browser"] == "shop"
    assert _call("A", "browser_navigate", url=PAGE)["browser"] == "work"


def test_compression_keeps_the_browser(rig):
    def cli_chat(session_id: str, **args) -> dict:
        def run():
            set_session_vars(session_id=session_id)
            return registry.dispatch("browser_navigate", {"url": PAGE, **args}, task_id=session_id)
        return json.loads(contextvars.Context().run(run))
    cli_chat("old", browser="work")
    named.carry_choice("old", "new")
    assert cli_chat("new")["browser"] == "work"


@pytest.mark.parametrize("address", [
    "http://192.168.1.5:9401", "http://127.0.0.1", "ws://127.0.0.1:9401/devtools/browser/x", "", "http://127.0.0.1:x",
    "http://[::1:9401",
])
def test_only_a_loopback_host_and_port_is_usable(rig, address):
    _configure({"named_browsers": {"work": address}})
    out = _call("A", "browser_navigate", url=PAGE, browser="work")
    assert "'work'" in out["error"] and "loopback" in out["error"]
    assert rig.commands == []


def test_browser_that_answers_with_another_machines_socket_is_refused(rig):
    rig.work.ws = "ws://browser.example:9222/devtools/browser/x"
    assert "'work'" in _call("A", "browser_navigate", url=PAGE, browser="work")["error"]
    assert rig.commands == []


def test_a_choice_outlives_its_name_in_the_config(rig):
    """Emptying the map must not move a chat to another signed-in account."""
    _call("A", "browser_navigate", url=PAGE, browser="work")
    rig.commands.clear()
    _configure({"cdp_url": rig.shop.url})
    assert "'work'" in _call("A", "browser_navigate", url=PAGE)["error"]
    assert rig.commands == []
    assert _call("A", "browser_navigate", url=PAGE, browser="default")["success"]
    assert ("sid-A", "open", rig.shop.ws) in rig.commands


def test_identity_lease_outranks_the_choice(rig, monkeypatch):
    """The lease is granted by the very navigate that then creates the session."""
    _call("A", "browser_navigate", url=PAGE, browser="work")
    rig.commands.clear()

    def open_lease(*_a, **_k):
        lease = SimpleNamespace(url=rig.shop.url, identity="id", klass="read", alive=lambda: True)
        monkeypatch.setattr(browser_lease, "_selected", ("id", "read"))
        monkeypatch.setattr(browser_lease, "_active", lease)
        return lease, None
    monkeypatch.setattr(rail_preflight, "_owned_task", lambda: "t_1")
    monkeypatch.setattr(browser_lease, "open_lease", open_lease)
    monkeypatch.setattr(browser_lease, "lease_info", lambda: None)
    out = _call("A", "browser_navigate", url=PAGE, lease_identity="id")
    assert out["success"] and "browser" not in out
    assert [c for c in rig.commands if c[1] == "open"] == [("sid-A", "open", rig.shop.ws)]


def test_refused_navigate_on_a_named_browser_leaves_the_hybrid_sidecar(rig, monkeypatch):
    sidecar = "sid-A::local"
    bt._active_sessions[sidecar] = {"session_name": "h_1", "session_key": sidecar, "owner_task_id": "sid-A"}
    bt._last_active_session_key["sid-A"] = sidecar
    assert not _call("A", "browser_navigate", url="http://127.0.0.1:8000/", browser="work").get("success")
    rig.commands.clear()
    _call("A", "browser_snapshot")
    assert {task for task, _command, _cdp in rig.commands} == {"sid-A"} and _targets(rig, "A") == {rig.work.ws}


@pytest.mark.parametrize("tool,args", [
    ("browser_dialog", {"action": "accept"}), ("browser_cdp", {"method": "Runtime.evaluate", "frame_id": "f"}),
])
@pytest.mark.parametrize("shop_open", [True, False])
def test_supervisor_of_the_previous_browser_is_never_used(rig, monkeypatch, tool, args, shop_open):
    """No session here, as under browser_exec: only the supervisor is left on ``work``."""
    used: list = []
    old = SimpleNamespace(cdp_url=rig.work.ws, stop=lambda: None, snapshot=lambda: used.append("frames"),
                          respond_to_dialog=lambda **_k: used.append("dialog") or {"ok": True})
    _call("A", "browser_navigate", url="http://127.0.0.1:8000/", browser="work")  # chosen; the page is refused
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", old)
    monkeypatch.setattr(browser_cdp_tool, "_browser_cdp_private_guard", lambda **_k: None)
    _configure({"named_browsers": {"work": rig.shop.url}, "cloud_provider": "local"})  # the name now points at another browser
    if not shop_open:
        rig.shop.close()
    out = _call("A", tool, **args)
    assert ("No CDP supervisor" if shop_open else "'work' is closed") in out["error"]
    assert used == []


class _OldSupervisor:
    """Still attached to ``cdp_url``; ``used`` names everything a tool asks of it."""

    def __init__(self, cdp_url: str):
        self.cdp_url, self.used = cdp_url, []

    def stop(self) -> None:
        pass

    def __getattr__(self, name):
        self.used.append(name)
        raise RuntimeError(name)


@pytest.mark.parametrize("has_session", [True, False])
@pytest.mark.parametrize("tool,args", [
    ("browser_dialog", {"action": "accept"}), ("browser_cdp", {"method": "Runtime.evaluate", "frame_id": "f"}),
    ("browser_snapshot", {}), ("browser_console", {"expression": "1"}), ("browser_vault_fill", {"handle": "h"}),
    ("browser_vault_save_login", {"label": "l"}), ("browser_vault_enter_code", {}),
])
def test_after_a_switch_no_tool_reaches_the_previous_supervisor(rig, monkeypatch, tool, args, has_session):
    monkeypatch.setattr(browser_cdp_tool, "_browser_cdp_private_guard", lambda **_k: None)
    _call("A", "browser_navigate", url=PAGE if has_session else "http://127.0.0.1:8000/", browser="work")
    old = _OldSupervisor(rig.work.ws)
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", old)
    rig.commands.clear()
    contextvars.Context().run(lambda: (set_session_vars(session_key="A"), named.choose("shop")))
    _call("A", tool, **args)
    assert old.used == [] and SUPERVISOR_REGISTRY.get("sid-A") is not old
    assert {cdp for _task, command, cdp in rig.commands if command != "close"} <= {rig.shop.ws}


@pytest.mark.parametrize("leave,kept", [("default", False), ("refused lease", False), ("lease", False), ("same address", True)])
def test_leaving_a_named_browser_leaves_its_supervisor(rig, monkeypatch, leave, kept):
    """No session here, as under browser_exec. ``same address``: the ordinary browser is that very browser."""
    refused_page = "http://127.0.0.1:8000/"
    used: list = []
    _call("A", "browser_navigate", url=refused_page, browser="work")
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", SimpleNamespace(
        cdp_url=rig.work.ws, stop=lambda: None, respond_to_dialog=lambda **_k: used.append("dialog") or {"ok": True}))
    if "lease" in leave:
        def open_lease(*_a, **_k):
            monkeypatch.setattr(browser_lease, "_selected", ("id", "read"))  # selected before the gate answers
            return (None, "not granted") if leave == "refused lease" else (SimpleNamespace(url=rig.shop.url), None)
        monkeypatch.setattr(rail_preflight, "_owned_task", lambda: "t_1")
        monkeypatch.setattr(browser_lease, "open_lease", open_lease)
        _call("A", "browser_navigate", url=refused_page, lease_identity="id")
    else:
        if kept:
            _configure({"named_browsers": {"work": rig.work.url}, "cdp_url": rig.work.url})
        _call("A", "browser_navigate", url=refused_page, browser="default")
    assert _call("A", "browser_dialog", action="accept").get("success") is kept
    assert used == (["dialog"] if kept else [])


def test_vault_refuses_a_browser_exec_page_in_another_browser(rig, monkeypatch):
    _call("A", "browser_navigate", url=PAGE, browser="work")
    monkeypatch.setattr(browser_use_cli, "is_browser_use_cli_mode", lambda: True)
    asked: list = []
    monkeypatch.setattr(browser_use_target, "_daemon_request", lambda route, _request: asked.append(route.cdp_url) or (1, {}))

    def fill(ws: str) -> dict:
        monkeypatch.setattr(browser_use_target, "route_for_task", lambda _task: route)
        route = browser_use_target.BrowserUseRoute({"BU_CDP_WS": ws}, ws, False)
        return _call("A", "browser_vault_fill", handle="h")
    assert "not in browser 'work'" in fill(rig.shop.ws)["error"] and asked == []
    fill(rig.work.ws)
    assert asked == [rig.work.ws]  # the chat's own browser gets past the check


def test_operator_cdp_env_does_not_move_browser_exec_off_the_choice(rig):
    def route() -> tuple:
        set_session_vars(session_key="A", session_id="sid-A")
        env = {"BU_CDP_URL": rig.shop.url}
        return browser_use_cli._resolve_backend_cdp(env, "sid-A"), env
    assert contextvars.Context().run(route) == (None, {"BU_CDP_URL": rig.shop.url})  # none chosen: as before
    _call("A", "browser_navigate", url=PAGE, browser="work")
    assert contextvars.Context().run(route) == (None, {"BU_CDP_WS": rig.work.ws})
    rig.work.close()
    assert "'work' is closed" in contextvars.Context().run(route)[0]


def test_vault_refuses_a_plugin_or_preview_page_while_a_name_is_chosen(rig, monkeypatch):
    asked: list = []
    page = SimpleNamespace(name="camofox", evaluate=lambda *_a, **_k: asked.append("page"))
    _call("A", "browser_navigate", url=PAGE, browser="work")
    monkeypatch.setattr(browser_vault_tool, "_page_backend", lambda _task: page)
    assert "camofox page is another browser" in _call("A", "browser_vault_fill", handle="h")["error"]
    assert asked == []


def test_vault_does_not_default_to_the_preview_while_a_name_is_chosen(rig):
    agent = SimpleNamespace(valid_tool_names={"drive_preview"})

    def is_default() -> bool:
        set_session_vars(session_key="A", session_id="sid-A")
        return inline_tool_executors._preview_is_default_vault_target(agent, "sid-A")
    assert contextvars.Context().run(is_default) is True
    _call("A", "browser_navigate", url="http://127.0.0.1:8000/", browser="work")  # chosen; no page is open
    assert contextvars.Context().run(is_default) is False


def test_another_loopback_address_is_usable(rig):
    _configure({"named_browsers": {"clickup": "http://127.0.0.2:19221"}})

    def override() -> str:
        set_session_vars(session_key="A")
        assert named.choose("clickup") is None
        return named.override_url()
    assert contextvars.Context().run(override) == "http://127.0.0.2:19221"


def test_empty_map_changes_nothing(rig):
    _configure({"cdp_url": rig.shop.url})
    assert bt._navigate_schema_overrides() == {}
    assert browser_tool_cdp._get_cdp_override_raw() == rig.shop.url
    out = _call("A", "browser_navigate", url=PAGE)
    assert out["success"] and "browser" not in out
    assert ("sid-A", "open", rig.shop.ws) in rig.commands
    assert "'work'" in _call("A", "browser_navigate", url=PAGE, browser="work")["error"]


def test_the_argument_lists_the_configured_names(rig):
    spec = bt._navigate_schema_overrides()["parameters"]["properties"]["browser"]
    assert spec["enum"] == ["shop", "work", "default"]


# --- browser.named_browsers_explicit_only: ``shop`` is one signed-in window nobody may land in unasked ---


@pytest.fixture
def explicit(rig):
    """``shop`` is explicit-only; ``reached()``: the browsers commands went to since it was last asked (None: ordinary)."""
    _explicit_only(rig, ["shop"])

    def reached() -> list:
        seen = [cdp for _task, command, cdp in rig.commands if command != "close"]
        rig.commands.clear()
        return seen
    rig.reached = reached
    return rig


def _explicit_only(rig, names) -> None:
    _configure({"named_browsers": {"work": rig.work.url, "shop": rig.shop.url}, "cloud_provider": "local",
                "named_browsers_explicit_only": names})


@pytest.mark.parametrize("before", ["", "work"])
@pytest.mark.parametrize("turns", [("t1", "t1"), ("t1", "t2"), ("", "")])
def test_explicit_only_browser_is_never_the_default_of_a_later_navigate(explicit, before, turns):
    """The fault: a public page opened, no browser named, in the signed-in window."""
    if before:
        _call("A", "browser_navigate", url=PAGE, browser=before)
    explicit.reached()
    out = _call("A", "browser_navigate", turn=turns[0], url=PAGE, browser="shop")
    assert out["success"] and out["browser"] == "shop" and set(explicit.reached()) == {explicit.shop.ws}
    out = _call("A", "browser_navigate", turn=turns[1], url=PAGE)
    assert out["success"] and out.get("browser", "") == before and "browser_note" not in out
    assert set(explicit.reached()) == {explicit.work.ws if before else None}


@pytest.mark.parametrize("before", ["", "work"])
def test_other_tools_reach_the_explicit_page_until_the_turn_ends(explicit, before):
    if before:
        _call("A", "browser_navigate", url=PAGE, browser=before)
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    explicit.reached()
    tools = (("browser_snapshot", {}), ("browser_click", {"ref": "@e1"}), ("browser_type", {"ref": "@e1", "text": "x"}))
    for tool, args in tools:
        assert _call("A", tool, turn="t1", **args)["success"]
        assert set(explicit.reached()) == {explicit.shop.ws}, tool
    _call("B", "browser_snapshot", turn="t1")  # another chat is not moved
    assert set(explicit.reached()) == {None}
    _call("A", "browser_snapshot", turn="t2")
    assert set(explicit.reached()) == {explicit.work.ws if before else None}


def test_an_unnamed_navigate_ends_the_explicit_choice_for_the_rest_of_the_turn(explicit):
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    _call("A", "browser_navigate", turn="t1", url=PAGE)
    explicit.reached()
    _call("A", "browser_click", turn="t1", ref="@e1")
    assert set(explicit.reached()) == {None}


def test_a_closed_explicit_browser_fails_and_leaves_no_choice(explicit):
    explicit.shop.close()
    out = _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    assert "'shop' is closed" in out["error"]
    assert "'shop' is closed" in _call("A", "browser_click", turn="t1", ref="@e1")["error"]
    assert explicit.reached() == []
    assert _call("A", "browser_navigate", turn="t1", url=PAGE)["success"] and set(explicit.reached()) == {None}


def test_a_subagent_does_not_start_on_the_chats_explicit_browser(explicit):
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    explicit.reached()
    assert "browser" not in _call("A", "browser_navigate", child="kid", turn="k1", url=PAGE)
    assert set(explicit.reached()) == {None}


def test_compression_inside_the_turn_keeps_the_explicit_page(explicit):
    def cli(session_id: str, tool: str, **args) -> dict:
        def run():
            set_session_vars(session_id=session_id)
            set_blackbox_turn(object(), "t1")
            return registry.dispatch(tool, args, task_id="task")
        return json.loads(contextvars.Context().run(run))
    cli("old", "browser_navigate", url=PAGE, browser="shop")
    explicit.reached()
    named.carry_choice("old", "new")
    cli("new", "browser_snapshot")
    assert set(explicit.reached()) == {explicit.shop.ws}


@pytest.mark.parametrize("first,args", [("browser_navigate", {"url": PAGE}), ("browser_snapshot", {})])
def test_a_choice_stored_before_the_name_became_explicit_only_is_dropped_and_said_once(rig, first, args):
    _call("A", "browser_navigate", url=PAGE, browser="shop")
    _explicit_only(rig, ["shop"])
    rig.commands.clear()
    out = _call("A", first, turn="t1", **args)
    assert out["success"] and "browser" not in out
    assert "'shop'" in out["browser_note"] and "ordinary browser" in out["browser_note"] and "\n" not in out["browser_note"]
    assert {cdp for _task, command, cdp in rig.commands if command != "close"} == {None}
    assert "browser_note" not in _call("A", "browser_navigate", turn="t1", url=PAGE)


def test_a_bare_name_in_the_config_is_explicit_only_too(rig):
    """``named_browsers_explicit_only: shop``: a missing pair of brackets must not open the window to every page."""
    _explicit_only(rig, "shop")
    _call("A", "browser_navigate", url=PAGE, browser="shop")
    assert "browser" not in _call("A", "browser_navigate", url=PAGE)


def test_the_argument_says_which_names_are_not_remembered(rig):
    def description() -> str:
        return bt._navigate_schema_overrides()["parameters"]["properties"]["browser"]["description"]
    plain = description()
    _explicit_only(rig, ["shop"])
    assert description().startswith(plain) and "shop" in description()[len(plain):]
    _explicit_only(rig, [])
    assert description() == plain


def _browser_exec_opens(chat: str, ws: str, *, turn: str) -> None:
    def run():
        set_session_vars(session_key=chat, session_id=f"sid-{chat}")
        set_blackbox_turn(object(), turn)
        with browser_use_target.selection_execution(f"sid-{chat}", {"BU_CDP_WS": ws}) as complete:
            complete(True)
    contextvars.Context().run(run)


@pytest.mark.parametrize("advertised", ["127.0.0.1", "localhost", "[::1]"])
def test_a_dialog_is_not_answered_in_the_explicit_browser_after_its_turn(explicit, monkeypatch, advertised):
    explicit.shop.ws = explicit.shop.ws.replace("127.0.0.1", advertised)
    contextvars.Context().run(lambda: (set_session_vars(session_key="A"), set_blackbox_turn(object(), "t1"),
                                       named.choose("shop")))  # browser_exec's page has no built-in session
    monkeypatch.setattr(browser_use_target, "_routes", {})
    _browser_exec_opens("A", explicit.shop.ws, turn="t1")
    used: list = []
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", SimpleNamespace(
        cdp_url=explicit.shop.ws, stop=lambda: None, respond_to_dialog=lambda **_k: used.append("dialog") or {"ok": True}))
    assert _call("A", "browser_dialog", turn="t1", action="accept")["success"]
    assert not _call("A", "browser_dialog", turn="t2", action="accept")["success"]
    assert used == ["dialog"]


@pytest.mark.parametrize("tool,args", [
    ("browser_vault_fill", {"handle": "h"}), ("browser_vault_save_login", {"label": "l"}), ("browser_vault_enter_code", {}),
])
@pytest.mark.parametrize("case,reaches", [
    ("same turn", True), ("next turn", False), ("stored before the list", False), ("ordinary is that browser", True),
    ("empty list", True),
])
@pytest.mark.parametrize("advertised", ["127.0.0.1", "localhost"])
def test_vault_leaves_the_explicit_page_browser_exec_opened(rig, monkeypatch, advertised, case, reaches, tool, args):
    """browser_exec leaves its page as the vault's target; that must not outlive the right to be in that browser,
    also when the browser advertises another loopback address than the configured one."""
    rig.shop.ws = rig.shop.ws.replace("127.0.0.1", advertised)
    if case != "stored before the list":
        _explicit_only(rig, [] if case == "empty list" else ["shop"])
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    monkeypatch.setattr(browser_use_cli, "is_browser_use_cli_mode", lambda: True)
    monkeypatch.setattr(browser_use_target, "_routes", {})
    _browser_exec_opens("A", rig.shop.ws, turn="t1")
    if case == "stored before the list":
        _explicit_only(rig, ["shop"])
    elif case == "ordinary is that browser":
        _configure({"named_browsers": {"shop": rig.shop.url}, "named_browsers_explicit_only": ["shop"], "cdp_url": rig.shop.url})
    elif case == "empty list":
        contextvars.Context().run(lambda: (set_session_vars(session_key="A"), named.choose("default")))
    asked: list = []
    monkeypatch.setattr(browser_use_target, "_daemon_request", lambda route, _request: asked.append(route.cdp_url) or (1, {}))
    out = _call("A", tool, turn="t1" if case in ("same turn", "empty list") else "t2", **args)
    assert asked == ([rig.shop.ws] if reaches else [])
    assert out["error_type"] == "selected_target_unavailable"  # the fake daemon grants no lease either way


def _vault_after_exec_on_shop(rig, monkeypatch, *, before_fill) -> tuple[list, dict]:
    """browser_exec opens a page in ``shop`` in turn t1, ``before_fill()``, then a vault fill in t2: the pages the vault
    asked its daemon for, and the routes left."""
    asked: list = []
    monkeypatch.setattr(browser_use_cli, "is_browser_use_cli_mode", lambda: True)
    monkeypatch.setattr(browser_use_target, "_routes", {})
    monkeypatch.setattr(browser_use_target, "_daemon_request", lambda route, _request: asked.append(route.cdp_url) or (1, {}))
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    _browser_exec_opens("A", rig.shop.ws, turn="t1")
    before_fill()
    assert not _call("A", "browser_vault_fill", turn="t2", handle="h").get("success")
    return asked, browser_use_target._routes


@pytest.mark.parametrize("names,kept", [(["shop"], False), ([], True)])
def test_the_explicit_page_is_no_vault_target_once_the_remembered_browser_is_back(rig, monkeypatch, names, kept):
    """``kept``: with an empty list the route stays, as before, and the vault refuses it by address."""
    _explicit_only(rig, names)
    _call("A", "browser_navigate", url=PAGE, browser="work")

    def back_on_work():
        if kept:  # nothing is explicit-only: ``shop`` was remembered, so the chat has to name ``work``
            contextvars.Context().run(lambda: (set_session_vars(session_key="A"), named.choose("work")))
    asked, routes = _vault_after_exec_on_shop(rig, monkeypatch, before_fill=back_on_work)
    assert asked == [] and bool(routes) is kept


def test_a_name_repointed_to_the_ordinary_browser_does_not_keep_its_old_page(rig, monkeypatch):
    """The page is still in the old window; only the name's address moved to ``browser.cdp_url``."""
    def repoint():
        _configure({"named_browsers": {"shop": rig.work.url}, "named_browsers_explicit_only": ["shop"], "cdp_url": rig.work.url})
    asked, routes = _vault_after_exec_on_shop(rig, monkeypatch, before_fill=repoint)
    assert asked == [] and not routes


@pytest.mark.parametrize("variable", ["BU_CDP_WS", "BU_CDP_URL"])
@pytest.mark.parametrize("operator,configured,reaches", [("work", "shop", False), ("shop", "work", True)])
def test_the_ordinary_browser_is_the_one_browser_exec_would_open(rig, monkeypatch, variable, operator, configured, reaches):
    """browser_exec takes the operator's ``BU_CDP_*`` before ``browser.cdp_url``; so does the page's right to stay."""
    _explicit_only(rig, ["shop"])

    def operator_override():
        browser = getattr(rig, operator)
        monkeypatch.setenv(variable, browser.ws if variable == "BU_CDP_WS" else browser.url)
        _configure({"named_browsers": {"shop": rig.shop.url}, "named_browsers_explicit_only": ["shop"],
                    "cdp_url": getattr(rig, configured).url})
    asked, routes = _vault_after_exec_on_shop(rig, monkeypatch, before_fill=operator_override)
    assert asked == ([rig.shop.ws] if reaches else []) and bool(routes) is reaches


@pytest.mark.parametrize("before,used", [("", "the ordinary browser"), ("work", "browser 'work'")])
@pytest.mark.parametrize("tool,args", [
    ("browser_snapshot", {}), ("browser_click", {"ref": "@e1"}), ("browser_press", {"key": "Enter"}),
    ("browser_cdp", {"method": "Browser.getVersion"}),
])
def test_the_first_call_after_the_turn_says_once_that_the_pick_ended(explicit, monkeypatch, tool, args, before, used):
    endpoints: list = []

    async def cdp_call(endpoint, *_a):
        endpoints.append(endpoint)
        return {}
    monkeypatch.setattr(browser_cdp_tool, "_cdp_call", cdp_call)
    monkeypatch.setattr(browser_cdp_tool, "_browser_cdp_private_guard", lambda **_k: None)
    if before:
        _call("A", "browser_navigate", url=PAGE, browser=before)
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    assert "browser_note" not in _call("A", tool, turn="t1", **args)
    explicit.reached(), endpoints.clear()
    assert _call("A", tool, turn="t2", **args)["browser_note"] == (
        f"The pick of browser 'shop' ended with the last turn; this ran in {used}; "
        "name it again with browser_navigate to go back.")
    assert explicit.shop.ws not in {*explicit.reached(), *endpoints}
    assert "browser_note" not in _call("A", tool, turn="t2", **args)


def test_an_ended_pick_and_a_dropped_choice_are_both_said(rig):
    _call("A", "browser_navigate", url=PAGE, browser="shop")
    _explicit_only(rig, ["shop"])
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    note = _call("A", "browser_snapshot", turn="t2")["browser_note"]
    assert "no longer stays on browser 'shop'" in note and "The pick of browser 'shop' ended" in note


@pytest.fixture
def native_vision(monkeypatch):
    """The main model sees images: ``browser_vision`` answers with the screenshot itself."""
    spawn = bts._spawn_and_collect

    def shoot(task_id, session, argv, command, *a, **k):
        if command == "screenshot":
            Path(argv[-1]).write_bytes(PNG)
        out = spawn(task_id, session, argv, command, *a, **k)
        return {**out, "data": {"path": argv[-1]}} if command == "screenshot" else out
    monkeypatch.setattr(bts, "_spawn_and_collect", shoot)
    monkeypatch.setattr(vision_tools, "_should_use_native_vision_fast_path", lambda: True)


def _said(envelope: dict, words: str) -> list[bool]:
    """Whether the text beside the image, and the summary a text-only provider gets instead, carry ``words``."""
    text, image = envelope["content"]
    assert image["type"] == "image_url" and image["image_url"]["url"].startswith("data:image/")
    return [words in text["text"], words in envelope["text_summary"]]


def test_a_native_screenshot_says_that_the_pick_ended(explicit, native_vision):
    look = {"question": "What is on this page?"}
    ended = "The pick of browser 'shop' ended with the last turn; this ran in browser 'work'"
    _call("A", "browser_navigate", url=PAGE, browser="work")
    _call("A", "browser_navigate", turn="t1", url=PAGE, browser="shop")
    during = _call("A", "browser_vision", turn="t1", **look)
    assert _said(during, "The pick of") == [False, False]
    explicit.reached()
    after = _call("A", "browser_vision", turn="t2", **look)
    assert set(explicit.reached()) == {explicit.work.ws}
    assert _said(after, ended) == [True, True]
    assert after["content"][1] == during["content"][1]
    assert _said(_call("A", "browser_vision", turn="t2", **look), "The pick of") == [False, False]


def test_a_native_screenshot_says_that_the_remembered_browser_was_dropped(rig, native_vision):
    _call("A", "browser_navigate", url=PAGE, browser="shop")
    _explicit_only(rig, ["shop"])
    look = {"question": "What is on this page?"}
    dropped = "no longer stays on browser 'shop'"
    assert _said(_call("A", "browser_vision", **look), dropped) == [True, True]
    assert _said(_call("A", "browser_vision", **look), dropped) == [False, False]


def _left_on_shop(rig, monkeypatch, *, session: bool) -> SimpleNamespace:
    """Turn t1 picked ``shop``, which advertises ``localhost`` for its configured ``127.0.0.1``, and browser_exec left
    a page and a supervisor there; ``session``: a built-in session too. ``seen()``: every browser reached since."""
    rig.shop.ws = rig.shop.ws.replace("127.0.0.1", "localhost")
    monkeypatch.setattr(browser_use_cli, "is_browser_use_cli_mode", lambda: True)
    monkeypatch.setattr(browser_use_target, "_routes", {})
    asked: list = []
    monkeypatch.setattr(browser_use_target, "_daemon_request", lambda route, _request: asked.append(route.cdp_url) or (1, {}))

    async def cdp_call(endpoint, *_a):
        asked.append(endpoint)
        return {"targetInfos": []}
    monkeypatch.setattr(browser_cdp_tool, "_cdp_call", cdp_call)
    _call("A", "browser_navigate", turn="t1", url=PAGE if session else "http://127.0.0.1:8000/", browser="shop")
    _browser_exec_opens("A", rig.shop.ws, turn="t1")
    supervisor = _OldSupervisor(rig.shop.ws)
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", supervisor)
    rig.commands.clear(), rig.supervised.clear(), asked.clear()

    def seen() -> set:
        return ({cdp for _task, command, cdp in rig.commands if command != "close"} | {cdp for _task, cdp in rig.supervised}
                | set(asked) | ({rig.shop.ws} if supervisor.used else set()))
    return SimpleNamespace(seen=seen, asked=asked, supervisor=supervisor)


@pytest.mark.parametrize("ordinary,session,turn", [
    ("", False, "t1"), ("", False, "t2"), ("remembered", True, "t2"), ("operator", False, "t2"),
])
@pytest.mark.parametrize("tool,args", [
    ("browser_navigate", {"url": PAGE}), ("browser_snapshot", {}), ("browser_click", {"ref": "@e1"}),
    ("browser_type", {"ref": "@e1", "text": "x"}), ("browser_press", {"key": "Enter"}),
    ("browser_vision", {"question": "q"}), ("browser_console", {}), ("browser_console", {"expression": "1"}),
    ("browser_cdp", {"method": "Browser.getVersion"}), ("browser_cdp", {"method": "DOM.getDocument", "frame_id": "f"}),
    ("browser_dialog", {"action": "accept"}), ("browser_vault_fill", {"handle": "h"}),
    ("browser_vault_save_login", {"label": "l"}), ("browser_vault_enter_code", {}),
])
def test_no_call_reaches_the_explicit_browser_after_its_turn(rig, native_vision, monkeypatch, tool, args, ordinary, session, turn):
    """Turn t1 is the control: the same call does reach it there. ``operator``: BU_CDP_WS is that very browser, so it
    is the one browser_exec opens unasked and the vault may act there; ``browser.cdp_url``, where every other tool
    goes, is another."""
    _explicit_only(rig, ["shop"])
    if ordinary == "remembered":
        _call("A", "browser_navigate", url=PAGE, browser="work")
    left = _left_on_shop(rig, monkeypatch, session=session)
    if ordinary == "operator":
        monkeypatch.setenv("BU_CDP_WS", rig.shop.ws)
        _configure({"named_browsers": {"shop": rig.shop.url}, "named_browsers_explicit_only": ["shop"],
                    "cdp_url": rig.work.url, "cloud_provider": "local"})
    if turn == "t1" and tool == "browser_navigate":
        args = {**args, "browser": "shop"}
    _call("A", tool, turn=turn, **args)
    assert (rig.shop.ws in left.seen()) is (turn == "t1" or (ordinary == "operator" and "vault" in tool)), left.seen()


def test_a_supervisor_leaves_the_explicit_browser_whose_name_left_the_config(rig, monkeypatch):
    """The route still says as which name it was opened."""
    _explicit_only(rig, ["shop"])
    left = _left_on_shop(rig, monkeypatch, session=False)
    _configure({"named_browsers": {}, "named_browsers_explicit_only": ["shop"], "cloud_provider": "local"})
    assert not _call("A", "browser_dialog", turn="t2", action="accept")["success"]
    assert left.seen() == set()


def test_a_framed_call_is_judged_in_the_browser_it_runs_in(rig, monkeypatch):
    """No named browser here: browser_exec's supervisor is on the operator's BU_CDP_WS, ``browser.cdp_url`` is another
    browser, and a parallel browser_exec replaces the supervisor while the guard is reading."""
    _configure({"cdp_url": rig.work.url})
    old, new = _OldSupervisor(rig.shop.ws), _OldSupervisor(rig.work.ws)
    monkeypatch.setitem(SUPERVISOR_REGISTRY._by_task, "sid-A", old)
    judged: list = []

    async def cdp_call(endpoint, *_a):
        judged.append(endpoint)
        SUPERVISOR_REGISTRY._by_task["sid-A"] = new
        return {"targetInfos": [{"targetId": "f", "type": "page", "url": PAGE}]}
    monkeypatch.setattr(browser_cdp_tool, "_cdp_call", cdp_call)
    monkeypatch.setattr(browser_url_policy, "eval_ssrf_guard_active", lambda: True)
    _call("A", "browser_cdp", method="DOM.getDocument", frame_id="f")
    assert judged == [rig.shop.ws] and old.used and not new.used
