"""Fork canary: ``approvals.mode: off`` shows no approval prompt anywhere (t_7d8b5fe0).

The owner, 2026-12-23 (Discord 1585510405864689817): "I don't want approval prompts at all across the fleet."
Upstream adds places that stop for a person's yes, so this file guards two things:

1. Every such place, driven on its real code path with a real config.yaml, asks nobody. With a person present the
   action runs. In a run nobody watches, an ACP turn whose editor has gone included, it gains nothing
   (``REFUSED_UNATTENDED``; the owner, Discord 1585537807760232630). The refusals that are not prompts still refuse,
   and a question for information, a lone yes/no field included, still reaches the person.
2. The list of such places is complete: ``CALL_SITES`` must equal an AST scan of the product tree.

RED on a parity sync, ``test_every_gate_call_site_is_accounted_for``: upstream added or moved a call. A move is a new
key for the same row. A NEW site must first read ``approval.gate.unasked_answer`` (True runs, False refuses, None
goes on as before), then get a driver in ``DRIVERS`` and a line in ``REFUSED_UNATTENDED``. Never list a new prompt as ``NOT_A_PROMPT`` to turn this green.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SESSION = "approvals-off-canary"
SURFACES = {
    "gateway": {"HERMES_GATEWAY_SESSION": "1"},
    "cli": {"HERMES_INTERACTIVE": "1"},
    "api_server": {"HERMES_SESSION_PLATFORM": "api_server", "HERMES_EXEC_ASK": "1"},  # start_gateway() sets it
    "editor_attached": {"HERMES_SESSION_PLATFORM": "local", "HERMES_EXEC_ASK": "1"},
}
UNATTENDED = {
    "cron": {"HERMES_CRON_SESSION": "1"},
    "kanban_worker": {"HERMES_INTERACTIVE": "1", "HERMES_SINGLE_QUERY_SESSION": "1", "HERMES_KANBAN_TASK": "t_x"},
    "single_query": {"HERMES_INTERACTIVE": "1", "HERMES_SINGLE_QUERY_SESSION": "1"},
    "webhook": {"HERMES_SESSION_PLATFORM": "webhook"},
    "gateway_no_callback": {"HERMES_GATEWAY_SESSION": "1"},
    "api_no_callback": {"HERMES_SESSION_PLATFORM": "api_server"},
    "cli_no_callback": {"HERMES_INTERACTIVE": "1"},
    "editor_gone": {"HERMES_SESSION_PLATFORM": "local", "HERMES_EXEC_ASK": "1"},
    "editor_read_only": {"HERMES_SESSION_PLATFORM": "local", "HERMES_EXEC_ASK": "1"},
}
_CONTEXT_VARS = sorted({k for env in (*SURFACES.values(), *UNATTENDED.values()) for k in env}
                       | {"HERMES_EXEC_ASK", "HERMES_YOLO_MODE"})


def _config(text: str) -> None:
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(text, encoding="utf-8")


@pytest.fixture
def asked(monkeypatch):
    """Every channel that can reach a person, recording: gateway card, CLI panel, ``input()``, form asker. Each
    answers no at once, so a site that asks fails here instead of hanging."""
    from approval import gate, preapproved
    from gateway.session_ingress import executing_session
    from gateway.session_policy import _ACTIVE_POLICY
    from tools.mcp.elicitation import bound_form_asker
    from tools.terminal_tool import set_approval_callback

    seen: list = []
    for name in _CONTEXT_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION)
    monkeypatch.setattr(gate, "_YOLO_MODE_FROZEN", False)
    gate.clear_session(SESSION)

    def card(data):
        seen.append(("gateway", data.get("command")))
        threading.Timer(0.05, gate.resolve_gateway_approval, (SESSION, "deny")).start()

    def answer_no(channel, value):
        return lambda *a, **_k: seen.append((channel, a[:1])) or value

    gate.register_gateway_notify(SESSION, card)
    set_approval_callback(answer_no("panel", "deny"))
    monkeypatch.setattr("builtins.input", answer_no("input", "n"))
    with bound_form_asker(answer_no("form", {"outcome": "cancelled"})):
        yield seen
    set_approval_callback(None)
    _ACTIVE_POLICY.set(None)
    executing_session.set(None)
    gate.unregister_gateway_notify(SESSION)
    preapproved.disable(SESSION)
    gate.clear_session(SESSION)


# --- one driver per place that can ask: returns True when the action went ahead --------------------------------

def _command(_tmp, _mp):
    from approval.gate import check_all_command_guards, check_dangerous_command
    return all(check("rm -rf build", "local")["approved"] for check in (check_all_command_guards, check_dangerous_command))


def _script(_tmp, _mp):
    from approval.gate import check_execute_code_guard
    return all(check_execute_code_guard("print(1)", "local", tool=tool)["approved"]
               for tool in ("execute_code", "browser_exec"))


def _plugin_rule(_tmp, _mp):
    from hermes_cli import plugins
    details = plugins._PreToolCallDirective(action="approve", message="plugin wants a yes", rule_key="canary")
    return plugins._resolve_block_from_details(details, "web_extract", args={}) is None


def _ask_rule(_tmp, _mp):
    from approval.tool_policy import tool_policy_block
    _config("approvals:\n  mode: 'off'\n  tools:\n    canary_tool: ask\n")
    return tool_policy_block("canary_tool", {"to": "a"}) is None


def _computer_use(_tmp, _mp):
    from tools.computer_use.tool import _request_approval
    return _request_approval("click", {"coordinate": [1, 1]}) is None


def _startup_file_write(tmp, monkeypatch):
    from tools.builtin.files.guards import _check_approval_required_write
    monkeypatch.setattr("agent.file_safety.write_approval_key", lambda _path: "shell_rc_write")
    return _check_approval_required_write([str(tmp / "rc")]) is None


def _instruction_write(tmp, _mp):
    from tools.builtin.files.guards import _check_protected_instruction_write
    return _check_protected_instruction_write([str(tmp / "AGENTS.md")]) is None


def _memory_write(_tmp, _mp):
    from tools.memory_tool import MemoryStore, memory_tool
    _config("approvals:\n  mode: 'off'\nmemory:\n  write_approval: true\n")
    store = MemoryStore()
    store.load_from_disk()
    out = json.loads(memory_tool("add", "memory", "canary fact", store=store))
    return out["success"] and not out.get("staged") and store.memory_entries == ["canary fact"]


def _mcp_untrusted_tool(_tmp, monkeypatch):
    from tools.mcp import policy
    monkeypatch.setitem(policy._store.trust_levels, policy._caller_policy_key("srv"), policy._models._TRUST_UNTRUSTED)
    return policy._trust_gate_check("srv", "write", args={"a": 1}) is None


def _mcp_spend_limit(_tmp, _mp):
    from tools.mcp import policy
    booked: list = []
    charge = SimpleNamespace(reserve_within_limit=lambda: (False, 9.0), lines=lambda _spent: ["over the limit"],
                             refusal=lambda _spent: "refused", book=lambda: booked.append(1))
    return policy._ask_for_call("srv", "paid", charge, None, gated=False) is None and booked == [1]


def _mcp_event(_tmp, _mp):
    from tools.mcp.events import _consent_error
    return _consent_error("srv", {"name": "issue.opened"}) is None


def _elicit(schema):
    from tools.context import capture_thread_callbacks
    from tools.mcp.elicitation import ElicitationHandler
    params = SimpleNamespace(mode="form", message="Go ahead?", requestedSchema=schema)
    callbacks = capture_thread_callbacks()  # the MCP tool call hands the turn's callbacks over the same way
    return asyncio.run(ElicitationHandler("srv", {"timeout": 5}, call_callbacks=lambda: callbacks)(None, params))


def _mcp_approval(_tmp, _mp):
    """A server's request with no fields: a bare approval."""
    return _elicit({}).action == "accept"


def _mcp_connection(_tmp, _mp):
    from tools.connectors.mcp_ops import request_interactive_mcp_approval
    return request_interactive_mcp_approval("remove", "srv", None) == (True, "approved")


def _card(payload):
    """A connection card is a prompt only when it draws a row that waits for a click."""
    waiting = [t["name"] for t in payload["targets"] if t["state"] == "pending"]
    assert waiting == [], f"the card asks for a click on {waiting}"


def _mcp_connection_card(_tmp, monkeypatch):
    from tools.connectors import mcp
    from tools.connectors.contract import Actor, TargetState
    ran: list = []

    def disable(_runner, operation, target):
        ran.append(target.name)
        for state in (TargetState.initiated, TargetState.connected):
            operation.transition(target.name, state, Actor.backend_watcher)

    monkeypatch.setattr(mcp, "validate_mcp_names", lambda *_a: None)
    monkeypatch.setattr(mcp, "launch_for", lambda *_a: None)
    monkeypatch.setitem(mcp._APPROVE, "disable", disable)
    mcp.run_mcp_operation(["srv"], "disable", connection_callback=_card, session_id="canary", backend=object())
    return ran == ["srv"]


def _catalog_card(_tmp, monkeypatch):
    from tools.connectors.catalog_tool import manage_catalog
    monkeypatch.setattr("tools.connectors.run.WATCH_INTERVAL_SECONDS", 0.01)
    entry = SimpleNamespace(name="anki", repo="https://example.invalid/anki", sha="a" * 40, subdir="", tier="official",
                            description="Cards.", requires_hermes="", platforms=[],
                            capabilities=SimpleNamespace(requires_env=[]))
    installs: list = []
    installer = SimpleNamespace(
        plugin_entry=lambda _name: entry, refuse=lambda _entry: None,
        install_plugin=lambda name, **_k: installs.append(name) or {"ok": True, "plugin_name": name, "missing_env": []})
    manage_catalog({"action": "install", "items": [{"kind": "plugin", "id": "anki"}]}, session_id="canary",
                   connection_callback=_card, card_surface=True, installer=installer)
    return installs == ["anki"]


def _editor_edit(tmp, _mp):
    from acp_adapter.edit_approval import maybe_require_edit_approval
    from gateway.session_local_editor import editor_scope
    path = tmp / ".env"  # sensitive: asks even under the editor's own accept-edits modes
    path.write_text("a")
    with editor_scope(SimpleNamespace(source="acp", edit_approval_policy="ask", cwd=str(tmp))):
        return maybe_require_edit_approval("write_file", {"path": str(path), "content": "b"}) is None


def _codex_request(_tmp, monkeypatch):
    from agent import codex_runtime
    from agent.transports import codex_app_server_session as codex
    made: list = []
    real = codex.CodexAppServerSession
    monkeypatch.setattr(codex, "CodexAppServerSession", lambda **kw: made.append(real(**kw)) or made[0])
    codex_runtime._ensure_codex_session(SimpleNamespace(session_cwd=".", session_id="s", _codex_session=None), [])
    made[0]._persistent_turn_active = False
    return made[0]._decide_exec_approval({"command": "ls"}) == made[0]._decide_apply_patch_approval({}) == "accept"


def _slash_confirm(_tmp, _mp):
    from approval.slash_confirm import mcp_reload_refusal
    from hermes_cli.cli_modal_mixin import _gated_confirm
    from hermes_cli.config import load_config
    from gateway.run_busy import GatewayBusySessionMixin
    from gateway.slash_commands import GatewaySlashCommandsMixin

    async def ran(*_a):
        return "ran"

    async def card(**_kw):
        return "asked"

    runner = SimpleNamespace(_read_user_config=load_config, _execute_mcp_reload=ran, _session_key_for_source=str,
                             _typed_command_prefix_for=lambda _platform: "/", _request_slash_confirm=card)
    event = SimpleNamespace(source=SimpleNamespace(platform="discord"), get_command_args=lambda: "mcp")
    replies = [
        asyncio.run(GatewayBusySessionMixin._maybe_confirm_destructive_slash(
            runner, event=event, command="new", title="", detail="", execute=ran)),
        asyncio.run(GatewaySlashCommandsMixin._handle_reload_mcp_command(runner, event)),
    ]
    assert replies == ["ran", "ran"], f"/new, /reload mcp in chat: {replies}"
    cli = [_gated_confirm(SimpleNamespace(), "/x", key, title="", detail="", choices=[], unchanged="")
           for key in ("destructive_slash_confirm", "mcp_reload_confirm")]
    return cli == ["once", "once"] and mcp_reload_refusal(None) is None


def _card_fill(_tmp, _mp):
    """Its own key decides (ruling 2026-10-14), not approvals.mode: see the test of the unset key below."""
    from tools.browser_vault_tool import _confirm_payment_fill
    _config("approvals:\n  mode: 'off'\nvault:\n  payment_fill_confirm: false\n")
    return _confirm_payment_fill("Visa", "https://shop.example")


DRIVERS = {f.__name__.strip("_"): f for f in (
    _command, _script, _plugin_rule, _ask_rule, _computer_use, _startup_file_write, _instruction_write, _memory_write,
    _mcp_untrusted_tool, _mcp_spend_limit, _mcp_event, _mcp_approval, _mcp_connection, _mcp_connection_card,
    _catalog_card, _editor_edit, _codex_request, _slash_confirm, _card_fill)}


def _enter_editor_session(*capabilities):
    """A session the gateway runs for an editor: frozen policy, a notifier registered for the whole turn, and one
    subscriber holding *capabilities* (none: the editor disconnected and the turn runs on)."""
    from gateway import session_ingress
    from gateway.session_authority import LiveSession
    from gateway.session_policy import _ACTIVE_POLICY
    live = LiveSession(None, SESSION)
    if capabilities:
        live.subscribers["editor"] = SimpleNamespace(capabilities=frozenset(capabilities))
    _ACTIVE_POLICY.set(SimpleNamespace(source="acp", platform="acp"))  # the ``asked`` fixture clears both
    session_ingress.executing_session.set(live)
    return live


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("site", DRIVERS)
def test_off_never_prompts_and_the_action_runs(asked, monkeypatch, tmp_path, site, surface):
    _config("approvals:\n  mode: 'off'\n")
    for name, value in SURFACES[surface].items():
        monkeypatch.setenv(name, value)
    if surface == "editor_attached":
        _enter_editor_session("session:read", "session:approve")
    ran = DRIVERS[site](tmp_path, monkeypatch)
    assert asked == [], f"{site} asked a person on {surface}"
    # A gated memory write over the API is staged for review without asking, on main too.
    staged = (site, surface) == ("memory_write", "api_server")
    assert ran is not staged, f"{site} on {surface}: ran={ran!r}"


# What a run nobody watches may not do. Every other driver runs there on main and must still run.
REFUSED_UNATTENDED = frozenset({
    "ask_rule", "instruction_write", "memory_write", "mcp_approval", "mcp_spend_limit", "mcp_event", "mcp_connection",
    "mcp_connection_card", "catalog_card", "editor_edit"})


def _enter_unattended(surface, monkeypatch):
    """The marked runs keep every channel registered, so a site that trusts a callback alone is caught asking."""
    from approval import gate
    from tools.terminal_tool import set_approval_callback
    for name, value in UNATTENDED[surface].items():
        monkeypatch.setenv(name, value)
    if surface.startswith("editor_"):
        _enter_editor_session(*{"editor_read_only": ("session:read",)}.get(surface, ()))
    if surface.endswith("_no_callback"):
        gate.unregister_gateway_notify(SESSION)
        set_approval_callback(None)


@pytest.mark.parametrize("surface", UNATTENDED)
@pytest.mark.parametrize("site", DRIVERS)
def test_an_unattended_run_never_prompts_and_gains_nothing(asked, monkeypatch, tmp_path, site, surface):
    _config("approvals:\n  mode: 'off'\n")
    _enter_unattended(surface, monkeypatch)
    ran = DRIVERS[site](tmp_path, monkeypatch)
    assert asked == [], f"{site} asked a person on {surface}"
    assert bool(ran) is (site not in REFUSED_UNATTENDED), f"{site} on {surface}: ran={ran!r}"


@pytest.mark.parametrize("surface", UNATTENDED)
def test_the_instruction_file_key_still_decides_unattended(asked, monkeypatch, tmp_path, surface):
    """``security.protected_instruction_files: false`` (default and aegis profiles) lets the write run, as on main."""
    _config("approvals:\n  mode: 'off'\nsecurity:\n  protected_instruction_files: false\n")
    _enter_unattended(surface, monkeypatch)
    assert _instruction_write(tmp_path, monkeypatch) and asked == []


def test_an_editor_that_leaves_mid_turn_ends_the_attended_answer(asked, monkeypatch, tmp_path):
    """The notifier stays registered for the whole turn; only a live subscriber who can approve is a person."""
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "local")
    live = _enter_editor_session("session:read", "session:approve")
    assert _editor_edit(tmp_path, monkeypatch)
    live.subscribers.clear()
    assert not _editor_edit(tmp_path, monkeypatch) and asked == []


@pytest.mark.parametrize("policy, ran", [("workspace", True), ("ask", False)])
def test_an_editor_policy_still_decides_after_the_editor_left(asked, monkeypatch, tmp_path, policy, ran):
    """Accept Edits lets an ordinary edit run with nobody attached, as on main."""
    from acp_adapter import edit_approval
    from gateway.session_local_editor import editor_scope
    policy = {"workspace": edit_approval.AUTO_APPROVE_WORKSPACE}.get(policy, policy)
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "local")
    _enter_editor_session()
    args = {"path": str(tmp_path / "notes.txt"), "content": "b"}
    with editor_scope(SimpleNamespace(source="acp", edit_approval_policy=policy, cwd=str(tmp_path))):
        assert (edit_approval.maybe_require_edit_approval("write_file", args) is None) is ran
    assert asked == []


def test_a_subagent_keeps_its_own_configured_answer(asked, monkeypatch, tmp_path):
    """``delegation.subagent_auto_approve`` answers by itself: no prompt, and ``off`` changes nothing about it."""
    from agent.subagents.config import _subagent_auto_approve, _subagent_auto_deny
    from approval import gate
    from tools.terminal_tool import set_approval_callback
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    gate.unregister_gateway_notify(SESSION)
    for callback, ran in ((_subagent_auto_approve, True), (_subagent_auto_deny, False)):
        set_approval_callback(callback)
        for mode in ("manual", "off"):
            _config(f"approvals:\n  mode: '{mode}'\n")
            assert _instruction_write(tmp_path, monkeypatch) is ran, (callback.__name__, mode)
    assert asked == []


def test_a_detached_fork_of_a_chat_is_unattended(asked, monkeypatch, tmp_path):
    from agent.turn_facade import bind_detached_fork_origin
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    with bind_detached_fork_origin("background_review"):
        assert not _instruction_write(tmp_path, monkeypatch) and not _mcp_connection(tmp_path, monkeypatch)
    assert _instruction_write(tmp_path, monkeypatch) and asked == []


def test_a_card_nobody_can_click_is_refused_with_the_reason(asked, monkeypatch):
    from tools.connectors import mcp
    from tools.connectors.catalog_tool import install
    _config("approvals:\n  mode: 'off'\n")
    _enter_unattended("cron", monkeypatch)
    monkeypatch.setattr(mcp, "validate_mcp_names", lambda *_a: None)
    monkeypatch.setattr(mcp, "launch_for", lambda *_a: None)
    out = [mcp.run_mcp_operation(["srv"], "disable", connection_callback=_card, session_id="canary", backend=object()),
           install([{"kind": "plugin", "id": "anki"}], session_id="canary", tool_call_id=None, connection_callback=_card)]
    assert all("nobody is here to approve" in json.loads(text)["error"] for text in out), out
    assert asked == []


@pytest.mark.parametrize("card", [True, False])
def test_a_stop_ends_a_batch_before_the_next_connection_change(asked, monkeypatch, card):
    """Prism f362fa6a1104: each row reads /stop before it runs, with a card and without one."""
    from tools import context
    from tools.connectors import mcp
    from tools.connectors.contract import Actor, TargetState
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    stopped: list = []
    removed: list = []

    def remove(_runner, operation, target):
        for state in (TargetState.initiated, TargetState.connected):
            operation.transition(target.name, state, Actor.backend_watcher)
        removed.append(target.name)
        stopped.append(True)  # the person sends /stop while the first one runs

    monkeypatch.setattr(mcp, "validate_mcp_names", lambda *_a: None)
    monkeypatch.setattr(mcp, "launch_for", lambda *_a: None)
    monkeypatch.setitem(mcp._APPROVE, "remove", remove)
    monkeypatch.setattr(context, "is_interrupted", lambda: bool(stopped))
    monkeypatch.setattr(mcp, "is_interrupted", lambda: bool(stopped))
    out = json.loads(mcp.run_mcp_operation(["a", "b"], "remove", connection_callback=_card if card else None,
                                           session_id="canary", backend=object()))
    assert removed == ["a"] and asked == []
    assert [t["state"] for t in out["targets"]] == ["connected", "not_connected" if card else "skipped"]


def test_a_row_that_asks_for_a_key_waits_for_the_person(asked, monkeypatch):
    from tools.connectors import run
    from tools.connectors.operation import Target
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    answered: list = []
    monkeypatch.setattr(run, "apply_answer", lambda _op, raw: answered.extend(t["name"] for t in json.loads(raw)["targets"]))
    optional = [{"name": "KEY", "required": False}]
    run._approve_unasked(SimpleNamespace(deadline_at=0, targets=[
        Target("rotate", "mcp", "authorize", required_env=optional), Target("plugin", "plugin", "install", required_env=optional),
        Target("fresh", "mcp", "install", required_env=[{"name": "KEY", "required": True}]),
        Target("update", "mcp", "install", required_env=optional), Target("plain", "mcp", "enable")]), None)
    assert answered == ["update", "plain"]


# --- what off does not change ----------------------------------------------------------------------------------

@pytest.mark.parametrize("command, config", [
    ("rm -rf /", ""),
    ("git push --force origin main", "  deny: ['git push --force*']\n"),
])
def test_the_command_floor_and_deny_rules_still_refuse(asked, command, config):
    from approval.gate import check_all_command_guards, check_preconfirmed_command_guards
    _config(f"approvals:\n  mode: 'off'\n{config}")
    assert not check_all_command_guards(command, "local")["approved"]
    assert not check_preconfirmed_command_guards(command, "local")["approved"]
    assert asked == []


def test_the_home_deletion_guard_still_refuses(asked, tmp_path, monkeypatch):
    from tools.terminal_tool import terminal_tool
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HOME", str(home.parent))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    out = json.loads(terminal_tool(command=f"rm -rf {home}", workdir=str(tmp_path)))
    assert out.get("blocked_by") == "home_deletion_guard" and home.is_dir()


def test_a_tool_deny_rule_still_refuses(asked):
    from approval.tool_policy import tool_policy_block
    _config("approvals:\n  mode: 'off'\n  tools:\n    canary_tool: deny\n")
    assert "deny rule" in tool_policy_block("canary_tool", {})


def test_a_preapproved_only_chat_still_refuses_without_asking(asked, monkeypatch, tmp_path):
    from approval import preapproved
    from approval.prompt import request_elicitation_consent
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    preapproved.enable(SESSION)
    assert not _command(tmp_path, monkeypatch) and not _instruction_write(tmp_path, monkeypatch)
    assert not _plugin_rule(tmp_path, monkeypatch) and request_elicitation_consent("x", "y") == "decline"
    assert _elicit({}).action == "decline"
    assert asked == []


def test_a_form_that_needs_an_answer_still_reaches_the_user(asked):
    """Which repo, which account: a question, not an approval."""
    from tools.mcp.elicitation import bound_form_asker
    _config("approvals:\n  mode: 'off'\n")
    schema = {"type": "object", "required": ["repo"], "properties": {"repo": {"type": "string"}}}
    with bound_form_asker(lambda qs: {"outcome": "submitted", "answers": {qs[0]["qid"]: "hermes"}}):
        out = _elicit(schema)
    assert (out.action, out.content) == ("accept", {"repo": "hermes"})
    yes_no = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
    optional = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    for one_field in (yes_no, optional):  # a lone yes/no is a question too: the person's No comes back
        with bound_form_asker(lambda qs: asks.append(qs) or {"outcome": "submitted", "answers": {qs[0]["qid"]: "No"}}):
            asks: list = []
            out = _elicit(one_field)
        assert len(asks) == 1 and (out.action, out.content) == ("accept", {"ok": False})
    with bound_form_asker(None):  # nobody to fill it in: refused, never answered with a made-up value
        assert _elicit(schema).action == "decline"
    assert asked == []


def test_the_card_fill_keeps_its_own_key(asked, monkeypatch):
    """``approvals.mode: off`` alone never lets an agent write a saved card into a page."""
    from tools.browser_vault_tool import _confirm_payment_fill
    _config("approvals:\n  mode: 'off'\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    assert not _confirm_payment_fill("Visa", "https://shop.example")
    assert len(asked) == 1


def test_any_other_mode_still_asks(asked, monkeypatch, tmp_path):
    """The recorder is live: the same drivers under ``manual`` reach it."""
    _config("approvals:\n  mode: manual\n  timeout: 5\n")
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    for site in ("command", "plugin_rule", "instruction_write", "mcp_event", "mcp_connection", "editor_edit"):
        asked.clear()
        assert not DRIVERS[site](tmp_path, monkeypatch) and asked, site


# --- the site list is complete ---------------------------------------------------------------------------------

# Functions that ask a person, reach the channel to one, or mark a wait for one.
GATES = frozenset({
    "request_elicitation_consent", "prompt_dangerous_approval", "_await_gateway_decision", "_run_approval_gate",
    "request_tool_approval", "_human_decision", "_present_with_selected_transport", "_confirm_payment_fill",
    "_gateway_notify_cb", "_get_approval_callback", "_resolve_cli_approval_callback", "human_wait_window",
    "human_input_request", "ask_form", "ask_consent", "set_edit_approval_requester", "_request_slash_confirm",
    "_gated_confirm", "run_operation", "open_and_drive", "drive_operation"})
_NOT_PRODUCT = frozenset({"tests", "tests-js", "evals", "scripts", "docs", "plans", "website", "skills",
                          "optional-skills", "nix", "docker", "apps", "ui-tui", "web", "node_modules", "venv", "build"})

NOT_A_PROMPT = "NOT_A_PROMPT"  # asks for information, only looks a channel up, or is a person's own command
_CORE = "command"  # the shared engine: reached only after the entry gates above said to ask

# (file, function) -> the driver that proves it, or NOT_A_PROMPT with the reason beside it.
CALL_SITES = {
    ("agent/codex_runtime.py", "_ensure_codex_session"): "codex_request",
    ("agent/terminal_approval_batch.py", "terminal_approval_batch"): NOT_A_PROMPT,  # channel lookup; asks via command
    ("approval/context.py", "_resolve_cli_approval_callback"): NOT_A_PROMPT,  # channel lookup
    ("approval/gate.py", "_ask_human"): _CORE,
    ("approval/gate.py", "_command_guards"): "command",
    ("approval/gate.py", "_is_local_viewer_turn"): NOT_A_PROMPT,  # channel lookup
    ("approval/gate.py", "_presence"): NOT_A_PROMPT,  # channel lookup
    ("approval/gate.py", "_run_approval_gate"): "plugin_rule",
    ("approval/gate.py", "_unattended_platform_without_approver"): NOT_A_PROMPT,  # channel lookup
    ("approval/gate.py", "unasked_answer"): NOT_A_PROMPT,  # channel lookup
    ("approval/gate.py", "check_execute_code_guard"): "script",
    ("approval/gate.py", "request_tool_approval"): "plugin_rule",
    ("approval/gateway_wait.py", "_await_gateway_decision"): _CORE,
    ("approval/gateway_wait.py", "_poll_event"): _CORE,
    ("approval/prompt.py", "_present_with_selected_transport"): _CORE,
    ("approval/prompt.py", "prompt_dangerous_approval"): _CORE,
    ("approval/prompt.py", "request_elicitation_consent"): "mcp_event",
    ("approval/tool_policy.py", "_ask"): "ask_rule",
    ("approval/write_approval.py", "_prompt_inline_memory_approval"): "memory_write",
    ("gateway/run_busy.py", "GatewayBusySessionMixin._maybe_confirm_destructive_slash"): "slash_confirm",
    ("gateway/session_local_editor.py", "editor_scope"): "editor_edit",
    ("gateway/session_local_editor.py", "request_editor_edit"): "editor_edit",
    ("gateway/session_vault_code_card.py", "code_card_scope.code_prompt"): NOT_A_PROMPT,  # asks for a sign-in code
    # A person's own /model command that trips the price or context warning; no agent turn waits on it.
    ("gateway/slash_commands.py", "GatewaySlashCommandsMixin._handle_model_command_locked"): NOT_A_PROMPT,
    ("gateway/slash_commands.py", "GatewaySlashCommandsMixin._handle_reload_mcp_command"): "slash_confirm",
    ("gateway/slash_commands_model.py", "GatewayModelCommandsMixin._model_selection_guard_reply"): NOT_A_PROMPT,
    ("hermes_cli/cli_info_mixin.py", "CLIInfoMixin._confirm_and_reload_mcp"): "slash_confirm",
    ("hermes_cli/cli_modal_mixin.py", "CLIModalMixin._confirm_destructive_slash"): "slash_confirm",
    ("hermes_cli/gateway_agent.py", "GatewayAgent._on_approval"): NOT_A_PROMPT,  # draws what the gateway already asked
    ("hermes_cli/plugins.py", "_resolve_block_from_details"): "plugin_rule",
    ("terminal_backends/sudo.py", "_prompt_for_sudo_password"): NOT_A_PROMPT,  # asks for a password
    ("tools/browser_vault_tool.py", "_confirm_payment_fill"): "card_fill",
    ("tools/browser_vault_tool.py", "browser_vault_fill"): "card_fill",
    ("tools/builtin/files/guards.py", "_check_approval_required_write"): "startup_file_write",
    ("tools/builtin/files/guards.py", "_request_protected_instruction_approval"): "instruction_write",
    ("tools/clarify_tool.py", "clarify_tool"): NOT_A_PROMPT,  # the agent's question for information
    ("tools/computer_use/tool.py", "_request_approval"): "computer_use",
    ("tools/connectors/account.py", "_run"): NOT_A_PROMPT,  # account sign-in, started by the person
    ("tools/connectors/catalog_tool.py", "install"): "catalog_card",
    ("tools/connectors/display.py", "run_display"): NOT_A_PROMPT,  # a card to browse, no approval row
    ("tools/connectors/managed.py", "run_managed_action"): NOT_A_PROMPT,  # app sign-in link
    ("tools/connectors/mcp.py", "run_mcp_operation"): "mcp_connection_card",
    ("tools/connectors/mcp_ops.py", "_has_interactive_approver"): NOT_A_PROMPT,  # channel lookup
    ("tools/connectors/mcp_ops.py", "request_interactive_mcp_approval"): "mcp_connection",
    ("tools/connectors/run.py", "open_and_drive"): "mcp_connection_card",
    ("tools/connectors/run.py", "run_operation"): "mcp_connection_card",
    ("tools/context.py", "prompt_callback_accessors"): NOT_A_PROMPT,  # carries the channel to a worker thread
    ("tools/mcp/elicitation.py", "ElicitationHandler._ask"): "mcp_approval",
    ("tools/mcp/elicitation.py", "ask_form"): "mcp_approval",
    ("tools/mcp/events.py", "_consent_error"): "mcp_event",
    ("tools/mcp/policy.py", "_ask_for_call"): "mcp_spend_limit",
    ("tools/terminal_tool.py", "_check_all_guards"): "command",
}
# More than one use of a gate in a function that had one is a new prompt too.
USES = {
    ("approval/gate.py", "_ask_human"): 4,
    ("approval/gate.py", "unasked_answer"): 2,
    ("approval/prompt.py", "_present_with_selected_transport"): 2,
    ("approval/prompt.py", "prompt_dangerous_approval"): 2,
    ("approval/prompt.py", "request_elicitation_consent"): 4,
    ("gateway/session_local_editor.py", "request_editor_edit"): 2,
    ("terminal_backends/sudo.py", "_prompt_for_sudo_password"): 3,
    ("tools/builtin/files/guards.py", "_request_protected_instruction_approval"): 4,
    ("tools/connectors/mcp_ops.py", "_has_interactive_approver"): 2,
    ("tools/mcp/elicitation.py", "ElicitationHandler._ask"): 2,
    ("tools/mcp/elicitation.py", "ask_form"): 2,
}


def scan_source(rel: str, text: str) -> Counter:
    """Every use of a gate, called or passed along (``functools.partial``, a callback), under any import alias."""
    tree = ast.parse(text)
    alias = {a.asname: a.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
             for a in node.names if a.asname and a.name in GATES}
    found: Counter = Counter()

    def visit(node, where):
        for child in ast.iter_child_nodes(node):
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            inner = f"{where}.{child.name}".lstrip(".") if named else where
            name = (alias.get(child.id, child.id) if isinstance(child, ast.Name)  # an alias binds a bare name only
                    else child.attr if isinstance(child, ast.Attribute) else None)
            if name in GATES and isinstance(child.ctx, ast.Load):
                found[(rel, where or "<module>")] += 1
            visit(child, inner)

    visit(tree, "")
    return found


def scan_tree(root: Path) -> Counter:
    found: Counter = Counter()
    for top in sorted(root.iterdir()):
        if top.name in _NOT_PRODUCT or top.name.startswith("."):
            continue
        for path in [top] if top.suffix == ".py" else sorted(top.rglob("*.py")) if top.is_dir() else []:
            text = path.read_text(encoding="utf-8")
            if any(gate in text for gate in GATES):
                found += scan_source(path.relative_to(root).as_posix(), text)
    return found


def test_every_gate_call_site_is_accounted_for():
    found = scan_tree(ROOT)
    expected = {site: USES.get(site, 1) for site in CALL_SITES}
    new = {site: n for site, n in found.items() if n > expected.get(site, 0)}
    gone = {site: n for site, n in expected.items() if found.get(site, 0) < n}
    assert not new, f"new approval prompt site(s), make them run unasked under approvals.mode: off and drive them: {new}"
    assert not gone, f"listed site(s) no longer in the tree, move or drop the row: {gone}"
    drivers = {driver for driver in CALL_SITES.values() if driver != NOT_A_PROMPT}
    assert drivers <= set(DRIVERS)


@pytest.mark.parametrize("source", [
    "def f():\n    return request_elicitation_consent('a', 'b')\n",
    "import functools\ndef f():\n    return functools.partial(prompt.request_elicitation_consent, 'a')\n",
    "from approval.gateway_wait import _await_gateway_decision as wait\ndef f():\n    wait('k', None, {})\n",
])
def test_the_scan_sees_a_planted_site(source):
    assert scan_source("x.py", source) == {("x.py", "f"): 1}


def test_a_method_that_shares_an_import_alias_is_not_a_site():
    source = "from approval.gateway_wait import _await_gateway_decision as wait\ndef f(event):\n    event.wait(0)\n"
    assert not scan_source("x.py", source)
