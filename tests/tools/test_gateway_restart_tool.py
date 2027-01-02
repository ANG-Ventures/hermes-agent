"""``gateway_restart``: a yes files one request that restarts the gateway at turn end; anything else files none.

Every test dispatches through the registry against a real runner, the real approval queue and the real dropbox.
Only the supervised-process probe, the session store's location and the final restart signal are stood in for.
"""

import asyncio
import contextlib
import json
import time
from dataclasses import replace

import pytest

import gateway.run as gateway_run
from approval import gate
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.deferred_restart import (
    DeferredRestartCoordinator,
    DeferredRestartRequest,
    reconcile_deferred_restarts_at_boot,
    submit_deferred_restart,
)
from gateway.session import SessionSource, SessionStore
from gateway.session_context import clear_session_vars, set_session_vars
from tests.gateway.restart_test_helpers import make_restart_runner
from tools.registry import discover_builtin_tools, registry
from tools.terminal_tool_guards import gateway_lifecycle_block

discover_builtin_tools()


class _Chat:
    """One Telegram chat mid-turn. *answerer* taps *answer* on every approval card; user 77 is the listed admin."""

    def __init__(self, home, monkeypatch, answer="once", answerer="77", chat_type="dm", user="77", admins=("77",),
                 platform=Platform.TELEGRAM, profile=None):
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: True)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        self.runner, self.adapter = make_restart_runner()
        self.runner.session_store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
        self.extra = {"allow_admin_from": list(admins), "group_allow_admin_from": list(admins)}
        self.runner.config.platforms.setdefault(platform, PlatformConfig(enabled=True)).extra.update(self.extra)
        self.source = SessionSource(platform=platform, chat_id="123", chat_type=chat_type, user_id=user, profile=profile)
        self.key = self.runner.session_store.get_or_create_session(self.source).session_key
        self.runner._running_agents[self.key] = object()
        monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: self.runner)
        self.answer, self.answerer, self.prompts = answer, answerer, []
        self.chat_type, self.user = chat_type, user

    def _ask(self, data):
        self.prompts.append(data)
        gate.restrict_gateway_approval_card_to_deny(self.key, data["request_id"], restricted=False)
        gate.resolve_gateway_approval_card(self.key, self.answer, data["request_id"], actor_id=self.answerer,
                                           extra=self.extra)

    def call(self, reason="load the new config", cron_session="", owner_message=None, waiting_commit=None, **session):
        tokens = set_session_vars(platform=self.source.platform.value, chat_id="123", chat_type=self.chat_type, user_id=self.user, user_name="Ace",
                                  actor_id=self.user, actor_name="Ace", session_key=self.key,
                                  cron_session=cron_session, **session)
        gate.register_gateway_notify(self.key, self._ask)
        try:
            return json.loads(registry.dispatch("gateway_restart", {
                "reason": reason, **({} if owner_message is None else {"owner_message": owner_message}),
                **({} if waiting_commit is None else {"waiting_commit": waiting_commit})}))
        finally:
            gate.unregister_gateway_notify(self.key)
            clear_session_vars(tokens)

    def requests(self):
        return self.runner._get_deferred_restart_coordinator().scan()


# The host's restart gate as the tool calls it: one record file, judged and spent as fleet/restart-approval.py (repo
# hermes-home) does, with its environment overrides. ``verified`` is the key of the message the gate read back from the
# chat as the owner's, None when it read none. ``record`` takes any message unless a file ``refuses`` says why not; like
# the real gate, a check reads the message back only for the gateway ``default``.
_GATE = """import json, os, sys, time
here, env = os.path.dirname(os.path.abspath(__file__)), os.environ
args = sys.argv[1:]
def arg(name):
    return args[args.index(name) + 1] if name in args else None
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"args": args, "session": env.get("HERMES_SESSION_KEY")}) + "\\n")
root = env.get("HERMES_HOME_ROOT") or os.path.join(os.path.expanduser("~"), ".hermes")
path = os.path.join(env.get("RESTART_APPROVALS_DIR") or os.path.join(root, "state", "restart-approvals"), "record.json")
if args[0] == "record":
    given = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
    refuses = os.path.join(here, "refuses")
    if os.path.exists(refuses):
        sys.exit(f"restart-approval: refused: --message {given.get('message')}: {open(refuses).read()}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump({"scope": [arg("--scope")], "expires": time.time() + 600, "consumed": [], "given": given,
               "owner": env.get("HERMES_SESSION_KEY"), "message": {"ref": given["message"]} if "message" in given else None,
               "source": given.get("source", "quote"), "verified": given.get("message") if arg("--scope") == "default" else None}, open(path, "w"))
    print(path)
    sys.exit(0)
if "--peek" not in args and os.path.exists(os.path.join(here, "swap.json")):  # recorded since the peek, same file name
    os.replace(os.path.join(here, "swap.json"), path)
dies = os.path.join(here, "dies")  # how the spending call dies, when it does: "before" or "after" the spend
die = open(dies).read() if os.path.exists(dies) and "--peek" not in args else ""
if not os.path.exists(path):
    print(json.dumps({"approved": False, "records": []}))
    sys.exit(13)
rec = json.load(open(path))
if die.startswith("before"):
    if die == "before, and it expires":
        json.dump({**rec, "expires": 0}, open(path, "w"))
    sys.exit(1)
scope = arg("--scope")
mine = (env.get("RESTART_APPROVAL_SESSION") or env.get("HERMES_SESSION_KEY"), env.get("WINDOW_CALLER_KEY"),
        env.get("RESTART_APPROVAL_HOLDER"))
ok = (scope in rec["scope"] and rec["expires"] > time.time() and scope not in rec["consumed"]
      and (rec["owner"] in mine or bool(env.get("RESTART_APPROVAL_TAKEOVER")))
      and arg("--expect-message") in (None, rec["verified"]))
if "--peek" not in args:
    ok = ok and arg("--expect-id") == "record.json" and not rec.get("held")
    if ok:
        rec["consumed"].append(scope)
        rec["by"] = {"caller": arg("--caller"), "pid": int(arg("--holder-pid"))}
        json.dump(rec, open(path, "w"))
        if die:
            sys.exit(1)
row = {"file": path, "message": rec.get("message"), "source": rec.get("source"), "consumed": {s: rec.get("by", {"caller": "another", "pid": 1}) for s in rec["consumed"]},
       **({"verified": {"id": "1", "key": rec["verified"]}} if rec["verified"] else {})}
print(json.dumps({"approved": ok, "records": [row] if ok or "--expect-id" in args else []}))
if not ok:
    print("RESTART REFUSED: the window is HELD by another executor.", file=sys.stderr)
sys.exit(0 if ok else 13)
"""


class _Gate:
    def __init__(self, chat, **record):
        from hermes_constants import get_default_hermes_root

        self.dir = get_default_hermes_root() / "fleet"
        self.dir.mkdir(parents=True)
        (self.dir / "restart-approval.py").write_text(_GATE, encoding="utf-8")
        self.owner = chat.key
        self.record = self.place(get_default_hermes_root(), **record)

    def place(self, root, **record):
        path = root / "state" / "restart-approvals" / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text(self.text(**record), encoding="utf-8")
        return path

    def text(self, **record):
        return json.dumps({"scope": ["default"], "expires": time.time() + 600, "consumed": [], "owner": self.owner,
                           "verified": "discord-m1", **record})

    def consumed(self):
        return json.loads(self.record.read_text(encoding="utf-8"))["consumed"]

    def _calls(self, verb):
        calls = [json.loads(line)["args"] for line in (self.dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        return [args for args in calls if args[0] == verb]

    def spends(self):
        return [args for args in self._calls("check") if "--peek" not in args]

    def records(self):
        return self._calls("record")


@pytest.fixture
def no_prompt(monkeypatch):
    """Any approval prompt of the tool fails the test, also one nobody could be shown."""
    def asked(*_args, **_kw):
        raise AssertionError("the tool prompted for a restart")
    monkeypatch.setattr("tools.gateway_restart_tool.request_elicitation_consent", asked)


@pytest.mark.parametrize("chat_args", [{}, {"admins": (), "chat_type": "group"}])
def test_the_message_the_call_names_is_recorded_and_spent_with_no_prompt(tmp_path, monkeypatch, no_prompt, chat_args):
    chat = _Chat(tmp_path, monkeypatch, **chat_args)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    out = chat.call("--no-interrupt", owner_message=" telegram:42 ")  # a reason that looks like a flag is still a reason
    assert out.get("status") == "filed", out
    assert len(chat.requests()) == 1 and gate_file.consumed() == ["default"]
    record = json.loads(gate_file.record.read_text(encoding="utf-8"))
    assert record["given"] == {"message": "telegram:42", "reason": "--no-interrupt", "recorded-by": "Ace (telegram:77)"}
    assert record["owner"] == chat.key and len(gate_file.records()) == 1


def test_with_no_record_and_no_message_the_call_asks_for_the_message_and_prompts_nobody(tmp_path, monkeypatch, no_prompt):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    error = chat.call()["error"]
    assert "owner_message" in error and "Nothing was filed" in error
    assert chat.requests() == [] and gate_file.records() == []


def test_a_message_the_gate_refuses_files_nothing_and_its_reason_reaches_the_agent(tmp_path, monkeypatch, no_prompt):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    (gate_file.dir / "refuses").write_text("it is over 24 hours old", encoding="utf-8")
    error = chat.call(owner_message="telegram:42")["error"]
    assert "restart-approval: refused: --message telegram:42: it is over 24 hours old" in error
    assert "venue: telegram" in error and "Nothing was filed" in error
    assert chat.requests() == [] and not gate_file.record.exists()


def test_waiting_code_restarts_by_the_gates_standing_rule_with_no_message_and_no_prompt(tmp_path, monkeypatch, no_prompt):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    assert chat.call(waiting_commit=" abc1234 ").get("status") == "filed"
    record = json.loads(gate_file.record.read_text(encoding="utf-8"))
    assert record["given"] == {"source": "rule:own-gateway", "waiting": "abc1234", "reason": "load the new config",
                               "recorded-by": "Ace (telegram:77)"}
    assert record["owner"] == chat.key and gate_file.consumed() == ["default"]
    assert [request.approval_record for request in chat.requests()] == ["record.json"]


@pytest.mark.parametrize("when", ["record", "spend"])
def test_a_rule_the_gate_does_not_release_files_nothing_and_its_reason_reaches_the_agent(tmp_path, monkeypatch, no_prompt, when):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    if when == "record":
        (gate_file.dir / "refuses").write_text("at most one restart an hour", encoding="utf-8")
    else:
        (gate_file.dir / "swap.json").write_text(gate_file.text(held=True), encoding="utf-8")
    error = chat.call(waiting_commit="abc1234")["error"]
    assert ("at most one restart an hour" if when == "record" else "HELD by another executor") in error
    assert "Nothing was filed" in error and chat.requests() == []


def test_his_message_goes_before_the_standing_rule(tmp_path, monkeypatch, no_prompt):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    assert chat.call(owner_message="telegram:42", waiting_commit="abc1234").get("status") == "filed"
    assert json.loads(gate_file.record.read_text(encoding="utf-8"))["given"]["message"] == "telegram:42"
    assert len(gate_file.records()) == 1


def test_an_unspent_record_is_spent_once_and_the_named_message_is_not_recorded_too(tmp_path, monkeypatch, no_prompt):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    assert chat.call(owner_message="telegram:42").get("status") == "filed"
    assert len(chat.requests()) == len(gate_file.spends()) == 1 and gate_file.records() == []


def test_a_gateway_whose_messages_the_gate_does_not_read_back_restarts_on_the_named_message(tmp_path, monkeypatch, no_prompt):
    """The gate reads a message back at a check only for the gateway that needs his word. A retry finds the record."""
    from hermes_constants import get_default_hermes_root

    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    home = get_default_hermes_root() / "profiles" / "aegis"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (gate_file.dir / "dies").write_text("before", encoding="utf-8")
    assert "still unspent" in chat.call(owner_message="telegram:42")["error"]
    (gate_file.dir / "dies").unlink()
    assert chat.call(owner_message="telegram:42").get("status") == "filed"
    assert gate_file.consumed() == ["aegis"] and len(gate_file.records()) == 1


def test_a_host_with_no_restart_gate_still_prompts(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch, answer="deny")
    assert "it was not approved" in chat.call(owner_message="telegram:42")["error"]
    assert len(chat.prompts) == 1 and chat.requests() == []


@pytest.mark.parametrize("chat_args", [
    {}, {"admins": ()}, {"admins": (), "chat_type": "group"}])  # his recorded word needs no admin list to ask from
def test_the_owners_recorded_word_restarts_with_no_prompt_and_is_spent_once(tmp_path, monkeypatch, chat_args):
    chat = _Chat(tmp_path, monkeypatch, answer="deny", **chat_args)
    gate_file = _Gate(chat)
    out = chat.call()
    assert out.get("status") == "filed", out
    assert chat.prompts == [] and len(chat.requests()) == 1
    assert gate_file.consumed() == ["default"]

    assert chat.call()["status"] == "already filed" and len(gate_file.spends()) == 1
    [request] = chat.requests()
    request.path.unlink()  # that restart is over: the same word gives no second one
    assert "error" in chat.call()
    assert chat.requests() == [] and len(gate_file.spends()) == 1


@pytest.mark.parametrize("record", [
    {"scope": ["aegis"]}, {"expires": 1.0}, {"consumed": ["default"]}, {"owner": "another-session"},
    {"verified": None},  # a quote: the gate read no message of his
    {"verified": None, "source": "policy:auto-window.json", "message": {"ref": "telegram:1"}},
])
def test_a_record_that_is_not_his_unspent_word_for_this_gateway_files_nothing(tmp_path, monkeypatch, no_prompt, record):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat, **record)
    assert "owner_message" in chat.call()["error"]
    assert chat.requests() == [] and gate_file.spends() == []


@pytest.mark.parametrize("script", ["import sys; sys.exit(1)", "print('{}')", "raise SystemExit('{')"])
@pytest.mark.parametrize("owner_message", [None, "telegram:42"])
def test_a_gate_that_gives_no_answer_files_nothing_and_prompts_nobody(tmp_path, monkeypatch, no_prompt, script, owner_message):
    chat = _Chat(tmp_path, monkeypatch)
    (_Gate(chat).dir / "restart-approval.py").write_text(script, encoding="utf-8")
    assert "othing was filed" in chat.call(owner_message=owner_message)["error"]
    assert chat.requests() == []


def test_a_recorded_word_the_gate_does_not_release_files_nothing_and_asks_nobody(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat, held=True)
    assert "HELD by another executor" in chat.call()["error"]
    assert chat.prompts == [] and chat.requests() == [] and gate_file.consumed() == []


@pytest.mark.parametrize("verified", [None, "discord-m2"])  # a standing policy; another message of his
def test_a_record_that_took_the_place_of_the_one_read_is_not_spent(tmp_path, monkeypatch, verified):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    (gate_file.dir / "swap.json").write_text(gate_file.text(verified=verified), encoding="utf-8")
    assert "Nothing was filed" in chat.call()["error"]
    assert gate_file.consumed() == [] and chat.requests() == [] and chat.prompts == []


@pytest.mark.parametrize("override", [
    "RESTART_APPROVAL_SESSION", "RESTART_APPROVAL_HOLDER", "RESTART_APPROVAL_TAKEOVER", "WINDOW_CALLER_KEY"])
def test_a_variable_the_gateway_inherited_does_not_spend_another_sessions_word(tmp_path, monkeypatch, no_prompt, override):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat, owner="another-session")
    monkeypatch.setenv(override, "another-session")
    assert "owner_message" in chat.call()["error"]
    assert gate_file.spends() == [] and chat.requests() == []


@pytest.mark.parametrize("override", [None, "HERMES_HOME_ROOT", "RESTART_APPROVALS_DIR"])
def test_a_word_recorded_in_another_installation_is_not_spent(tmp_path, monkeypatch, no_prompt, override):
    """Both installations call their gateway ``default``."""
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    gate_file.record.unlink()
    monkeypatch.setenv("HOME", str(tmp_path / "other"))
    gate_file.record = gate_file.place(tmp_path / "other" / ".hermes")
    if override:
        monkeypatch.setenv(override, str(gate_file.record.parents[2 if override == "HERMES_HOME_ROOT" else 0]))
    assert "owner_message" in chat.call()["error"]
    assert gate_file.consumed() == [] and chat.requests() == []


@pytest.mark.parametrize("name,own_gate", [("aegis", True), ("aegis", False), ("default", True)])
def test_a_nested_installation_spends_only_its_own_word(tmp_path, monkeypatch, name, own_gate):
    """A drill installation below the default root runs a gateway of the same name as the outer one."""
    from hermes_constants import get_default_hermes_root

    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "user" / ".hermes"))
    chat = _Chat(tmp_path, monkeypatch, answer="deny")
    outer = _Gate(chat, scope=[name])
    nested = get_default_hermes_root() / "drill"
    home = nested if name == "default" else nested / "profiles" / name
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert get_default_hermes_root() != nested  # the premise: the default root swallows a home below it
    if own_gate:
        (nested / "fleet").mkdir()
        (nested / "fleet" / "restart-approval.py").write_text(_GATE, encoding="utf-8")
    assert ("owner_message" if own_gate else "it was not approved") in chat.call()["error"]
    assert outer.consumed() == [] and chat.requests() == [] and len(chat.prompts) == int(not own_gate)

    if own_gate:
        inner = outer.place(nested, scope=[name])
        assert chat.call()["status"] == "filed" and chat.prompts == []
        assert json.loads(inner.read_text(encoding="utf-8"))["consumed"] == [name] and outer.consumed() == []


@pytest.mark.parametrize("scope", ["aegis", "default"])
def test_only_this_requests_own_spend_settles_a_gate_that_died(tmp_path, monkeypatch, scope):
    """An earlier spend by this very process, for another gateway or for an earlier request, is no receipt."""
    import os

    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    (gate_file.dir / "dies").write_text("before, and it expires", encoding="utf-8")
    script = gate_file.dir / "restart-approval.py"
    receipt = {scope: {"caller": "gateway_restart", "pid": os.getpid()}}
    script.write_text(_GATE.replace('**({"verified"', f'"consumed": {receipt!r}, **({{"verified"'), encoding="utf-8")
    assert "may have been spent" in chat.call()["error"]
    assert gate_file.consumed() == [] and chat.requests() == [] and chat.prompts == []


def test_a_request_that_cannot_be_stored_leaves_his_word_unspent(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    dropbox = chat.runner._get_deferred_restart_coordinator().requests_dir
    dropbox.parent.mkdir(parents=True, exist_ok=True)
    dropbox.write_text("in the way", encoding="utf-8")
    assert "still unspent" in chat.call()["error"]
    assert gate_file.consumed() == [] and chat.prompts == []

    dropbox.unlink()
    assert chat.call()["status"] == "filed"  # the same word, and no question
    assert gate_file.consumed() == ["default"] and chat.prompts == [] and len(chat.requests()) == 1


@pytest.mark.parametrize("dies,filed", [("before", False), ("after", True)])
def test_a_gate_that_dies_in_the_spend_leaves_his_word_unspent_or_the_request_filed(tmp_path, monkeypatch, dies, filed):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    (gate_file.dir / "dies").write_text(dies, encoding="utf-8")
    out = chat.call()
    assert (out.get("status") == "filed") is filed, out
    assert (gate_file.consumed() == ["default"]) is filed and len(chat.requests()) == int(filed)
    assert filed or "still unspent" in out["error"]
    assert chat.prompts == []


def test_when_nobody_can_say_whether_his_word_was_spent_the_error_says_so(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    script = gate_file.dir / "restart-approval.py"
    script.write_text(_GATE.replace("        if die:\n", "        os.remove(__file__)\n        if True:\n"), encoding="utf-8")
    error = chat.call()["error"]
    assert "may have been spent" in error and "nothing was filed" in error
    assert gate_file.consumed() == ["default"] and chat.requests() == [] and chat.prompts == []


def test_a_held_request_arms_only_once_it_is_approved(tmp_path, monkeypatch):
    """A /stop can end the turn while the gate is still deciding."""
    coordinator = DeferredRestartCoordinator(tmp_path, boot_id="1:2")

    def arm():
        return coordinator.arm_for_session("k", consume_breadcrumb=lambda _key: True)

    refused = coordinator.submit_held(session_key="k", reason="r", requester="Ace")
    assert arm() == "absent" and coordinator.pending_for_session("k") is None
    with monkeypatch.context() as patch:
        patch.setattr("pathlib.Path.unlink", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("read-only")))
        coordinator.withdraw_held(refused)
    assert arm() == "absent" and coordinator.pending_for_session("k") is None  # it could not be deleted
    coordinator.withdraw_held(refused)
    assert coordinator.scan() == []

    held = coordinator.submit_held(session_key="k", reason="r", requester="Ace")
    coordinator.approve_held(held)
    assert coordinator.pending_for_session("k").request_id == held.request_id and arm() == "armed"


def _boot(home, marked):
    return reconcile_deferred_restarts_at_boot(
        home, current_boot_id="2:2", boot_started_at=time.time() + 1, has_durable_mark=lambda _request: False,
        record_replay=marked.append, mark_in_memory=marked.append, flush_sessions=lambda: None,
        signal_restart=lambda: None)


def test_the_next_boot_drops_a_request_whose_approval_was_never_settled(tmp_path, caplog):
    """The gateway went away between storing the request and spending his word: nobody approved that restart."""
    coordinator, marked = DeferredRestartCoordinator(tmp_path, boot_id="1:2"), []
    held = coordinator.submit_held(session_key="k", reason="r", requester="Ace")
    assert _boot(tmp_path, marked) == 0
    assert marked == [] and list(coordinator.requests_dir.iterdir()) == []
    assert held.request_id in caplog.text


def _goes_away_in_the_spend(chat, gate_file, monkeypatch, dies):
    """The gateway's process ends inside the spending call: *dies* says on which side of the spend."""
    from tools import gateway_restart_tool as tool

    (gate_file.dir / "dies").write_text(dies, encoding="utf-8")
    ask = tool._gate_check

    def gone(*args, **kw):
        answer = ask(*args, **kw)
        if "--peek" not in args:
            raise SystemExit
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(tool, "_gate_check", gone)
        with pytest.raises(SystemExit):
            chat.call()
    [held] = chat.requests()
    assert held.state == "held"
    return held


def _next_boot(chat):
    """The runner's own boot step, in a process that remembers no approval. Returns the chat's session entry."""
    chat.runner._deferred_restart_coordinator = None
    chat.runner._boot_started_at = time.time() + 1
    chat.runner._reconcile_deferred_restarts_at_boot()
    assert chat.requests() == []
    return chat.runner.session_store._entries[chat.key]


@pytest.mark.parametrize("newer_word", [False, True])
def test_the_next_boot_is_the_restart_his_word_was_already_spent_for(tmp_path, monkeypatch, newer_word):
    """The gate spent his word, then the gateway went away before it could mark the request approved."""
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    held = _goes_away_in_the_spend(chat, gate_file, monkeypatch, "after")
    assert gate_file.consumed() == ["default"]
    if newer_word:  # the gate shows one record per gateway, an unspent one first, unless a check names another
        script = gate_file.dir / "restart-approval.py"
        script.write_text(_GATE.replace("rec = json.load(open(path))", "rec = json.load(open(path))\n"
                          "if '--expect-id' not in args: rec.update(consumed=[], by=None)"), encoding="utf-8")
    entry = _next_boot(chat)
    assert (entry.resume_pending, entry.resume_request_id) == (True, held.request_id)
    assert "load the new config" in entry.resume_handoff
    assert len(gate_file.spends()) == 1  # the boot only looked


_BROKEN_GATES = {"dead": "raise SystemExit(1)", "empty": "print('{}')",
                 "odd": """print('{"approved": false, "records": [null]}')"""}


@pytest.mark.parametrize("gate_after,logged", [
    ("unspent", "shows no spend of record.json"),
    ("another request's", "shows no spend of record.json"),
    ("dead", "gave no answer"),
    ("empty", "shows no spend of record.json"),
    ("gone", "has no restart gate"),
    ("odd", "could not be used (AttributeError"),
])
def test_the_next_boot_drops_a_held_request_the_gate_shows_no_spend_for(tmp_path, monkeypatch, caplog, gate_after, logged):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    held = _goes_away_in_the_spend(chat, gate_file, monkeypatch, "before" if gate_after == "unspent" else "after")
    script = gate_file.dir / "restart-approval.py"
    if gate_after == "another request's":
        record = json.loads(gate_file.record.read_text(encoding="utf-8"))
        record["by"]["caller"] = "gateway_restart:another"
        gate_file.record.write_text(json.dumps(record), encoding="utf-8")
    elif gate_after in _BROKEN_GATES:
        script.write_text(_BROKEN_GATES[gate_after], encoding="utf-8")
    elif gate_after == "gone":
        script.unlink()
    entry = _next_boot(chat)
    assert not entry.resume_pending and not entry.resume_handoff
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Dropping restart request")]
    assert held.request_id in line and logged in line


def test_a_gate_that_hangs_holds_the_next_boot_up_once_and_briefly(tmp_path, monkeypatch, caplog):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    monkeypatch.setattr("gateway.deferred_restart.BOOT_GATE_BUDGET_S", 1.0)
    coordinator = chat.runner._get_deferred_restart_coordinator()
    held = [coordinator.submit_held(session_key=chat.key, reason="r", requester="Ace", approval_record="record.json")
            for _ in range(3)]
    asked = gate_file.dir / "asked"
    (gate_file.dir / "restart-approval.py").write_text(
        f"import time\nopen({str(asked)!r}, 'a').write('x')\ntime.sleep(60)", encoding="utf-8")
    start = time.monotonic()
    entry = _next_boot(chat)
    assert time.monotonic() - start < 20  # not the gate's 60 s, nor the 90 s a chat turn gives it
    assert asked.read_text(encoding="utf-8") == "x"
    assert not entry.resume_pending
    dropped = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Dropping restart request")]
    assert len(dropped) == 3 and all("TimeoutExpired" in line for line in dropped)
    assert all(any(request.request_id in line for line in dropped) for request in held)


def test_a_request_first_filed_in_another_profiles_turn_is_found_by_the_next_boot(tmp_path, monkeypatch):
    """The coordinator is the gateway's, whichever served profile's turn is the first to need it."""
    chat = _Chat(tmp_path, monkeypatch)
    monkeypatch.setattr(gateway_run, "_IMPORT_HERMES_HOME", tmp_path)  # the launch home, not a re-pointed one
    work = tmp_path / "profiles" / "work"
    work.mkdir(parents=True)
    with gateway_run._profile_runtime_scope(work):
        filed = chat.runner._get_deferred_restart_coordinator().submit_approved(
            session_key=chat.key, reason="load the new config", requester="Ace")
    entry = _next_boot(chat)
    assert (entry.resume_pending, entry.resume_request_id) == (True, filed.request_id)


@pytest.mark.parametrize("state", ["approved", "", "../held"])
def test_a_request_in_no_known_state_is_not_written(tmp_path, state):
    home = tmp_path / "home"
    with pytest.raises(ValueError, match="invalid deferred restart state"):
        submit_deferred_restart(home, session_key="k", handoff="h", boot_id="1:2", state=state)
    assert not home.exists()


@pytest.mark.parametrize("disk_fails", [False, True])
def test_an_approved_request_needs_no_write_to_arm_and_survives_to_the_next_boot(tmp_path, monkeypatch, disk_fails):
    """His word is already spent when the request is approved, so a disk that fails then must not lose the restart."""
    coordinator, marked = DeferredRestartCoordinator(tmp_path, boot_id="1:2"), []
    held = coordinator.submit_held(session_key="k", reason="r", requester="Ace")
    with monkeypatch.context() as patch:
        if disk_fails:
            patch.setattr("os.replace", lambda *_a: (_ for _ in ()).throw(OSError("read-only")))
        coordinator.approve_held(held)
    assert coordinator.pending_for_session("k").request_id == held.request_id
    if disk_fails:
        assert coordinator.arm_for_session("k", consume_breadcrumb=lambda _key: False) == "armed"
    assert _boot(tmp_path, marked) == 1 and {request.request_id for request in marked} == {held.request_id}


@pytest.mark.parametrize("caller", ["_cron", "_worker", "_subagent"])
def test_a_recorded_word_is_not_spent_by_a_caller_that_is_no_chat_turn(tmp_path, monkeypatch, caller):
    chat = _Chat(tmp_path, monkeypatch)
    gate_file = _Gate(chat)
    context, session = globals()[caller](monkeypatch)
    with context:
        assert "Nothing was filed" in chat.call(**session)["error"]
    assert gate_file.consumed() == [] and chat.requests() == []


def test_an_approved_call_files_one_request_with_its_requester_and_reason(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    out = chat.call()
    again = chat.call("load it once more")

    assert out["success"] and out["status"] == "filed"
    assert again["status"] == "already filed" and again["request_id"] == out["request_id"]
    [request] = chat.requests()
    assert (request.session_key, request.state) == (chat.key, "submitted")
    assert request.requester == "Ace (telegram:77)" and request.reason == "load the new config"
    [prompt] = chat.prompts  # the second call asked nobody
    assert "load the new config" in prompt["command"]


@pytest.mark.parametrize("approvers", [["*"], ["88"]])
def test_only_a_listed_admins_yes_files_the_request(tmp_path, monkeypatch, approvers):
    """In a group, whoever asked and whatever ``approvals.approvers`` grants, only an admin's yes counts."""
    monkeypatch.setattr("approval.context._get_approval_config", lambda: {"mode": "manual", "approvers": approvers})
    monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
    chat = _Chat(tmp_path, monkeypatch, answerer="88", chat_type="group", user="88")
    assert "no admin answered" in chat.call()["error"]
    assert chat.requests() == []
    assert "Only an admin listed in telegram's extra.group_allow_admin_from can approve" in chat.prompts[0]["description"]

    chat.answerer = "77"
    assert chat.call()["status"] == "filed"
    assert len(chat.requests()) == 1


@pytest.mark.parametrize("session", [
    {"admins": ()}, {"admins": (), "chat_type": "group"}, {"user": "88"}])
def test_a_chat_no_admin_can_answer_in_is_refused_unasked(tmp_path, monkeypatch, session):
    chat = _Chat(tmp_path, monkeypatch, **session)
    out = chat.call()
    assert "admin listed in telegram's extra." in out["error"] and "Nothing was filed" in out["error"]
    assert chat.prompts == [] and chat.requests() == []


@pytest.mark.parametrize("owner_ids,allowed,filed", [
    ({"telegram": "88"}, "", True),
    ({"telegram": "77"}, "88", False),  # the owner id decides, not who is let in
    ({"telegram": ["88", "99"]}, "", True),  # two accounts of the one owner
    ({"discord": "88"}, "88", True),
    ({}, "88", True),
    ({}, "88,77", False),
    ({}, "*", False),
    ({}, "", False),
])
def test_with_no_admin_list_only_the_one_known_owner_approves_in_their_direct_chat(
        tmp_path, monkeypatch, owner_ids, allowed, filed):
    monkeypatch.setattr("hermes_cli.config.read_host_root_config",
                        lambda: {"gateway": {"owner_reach": {"owner_ids": owner_ids}}})
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", allowed)
    monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
    chat = _Chat(tmp_path / "dm", monkeypatch, admins=(), user="88", answerer="77")
    first = chat.call()
    assert chat.requests() == []  # another person's yes, or nobody asked
    assert ("no admin answered" if filed else "nobody is listed there") in first["error"]
    chat.answerer = "88"
    assert (chat.call().get("status") == "filed") is filed
    assert len(chat.requests()) == int(filed)

    group = _Chat(tmp_path / "group", monkeypatch, admins=(), user="88", answerer="88", chat_type="group")
    assert "group_allow_admin_from" in group.call()["error"] and group.prompts == []


@pytest.mark.parametrize("bot,runs_in,filed", [
    ("default", "default", True),
    ("default", "satellite", False),  # profile_routes sent the default bot's message to another profile
    (None, "default", False),  # nothing recorded which bot received it
])
def test_the_only_allowed_user_is_the_owner_only_where_the_receiving_bots_own_profile_runs_the_turn(
        tmp_path, monkeypatch, bot, runs_in, filed):
    """The turn reads the allowed users of the profile that runs it. Under a route those are not the users of the bot
    that received the message, so being the only one there does not make a person the gateway's owner."""
    from hermes_cli.profiles import get_profile_dir

    monkeypatch.setattr("agent.secret_scope._MULTIPLEX_ACTIVE", True)
    home = get_profile_dir(runs_in)
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("TELEGRAM_ALLOWED_USERS=88\n")
    chat = _Chat(tmp_path, monkeypatch, admins=(), user="88", answerer="88",
                 profile=None if runs_in == "default" else runs_in)
    chat.runner.config.multiplex_profiles = True
    chat.runner.session_store._entries[chat.key].transport_profile = bot
    with gateway_run._profile_runtime_scope(home):
        out = chat.call()
    assert (out.get("status") == "filed") is filed
    assert len(chat.requests()) == len(chat.prompts) == int(filed)


@pytest.mark.parametrize("user,chat_type,filed", [
    ("15550001111@s.whatsapp.net", "dm", True),
    ("15550001111:7@s.whatsapp.net", "dm", True),  # the same account's linked device
    ("15550001111@s.whatsapp.net", "group", True),
    ("15550002222@s.whatsapp.net", "dm", False),
    ("15550001111@lid", "dm", False),  # an unmapped LID can spell a listed number
])
def test_a_whatsapp_admin_listed_by_phone_number_may_ask_and_answer(tmp_path, monkeypatch, user, chat_type, filed):
    from gateway.platforms.base import MessageEvent

    monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
    chat = _Chat(tmp_path, monkeypatch, admins=("+15550001111",), user=user, chat_type=chat_type,
                 platform=Platform.WHATSAPP)
    monkeypatch.setattr(chat.runner, "_session_key_for_source", lambda _source: chat.key)
    replies, pending = [], []

    def type_approve(data):
        chat.prompts.append(data)
        for sender in ("15550002222@s.whatsapp.net", user):  # someone else's yes comes first
            event = MessageEvent(text="/approve", source=replace(chat.source, user_id=sender))
            replies.append(asyncio.run(chat.runner._handle_approve_command(event)))
            pending.append(gate.has_pending_request(chat.key, data["request_id"]))

    chat._ask = type_approve
    out = chat.call()
    assert (out.get("status") == "filed") is filed, (out, replies)
    assert len(chat.requests()) == len(chat.prompts) == int(filed)
    assert pending == ([True, False] if filed else [])


@pytest.mark.parametrize("config", [{}, {"approvers": ["88"]}, {"approvers_only": True}])
def test_every_other_prompt_keeps_the_configured_approvers(tmp_path, monkeypatch, config):
    from approval.context import exec_prompt_authority
    from approval.prompt import request_elicitation_consent

    monkeypatch.setattr("approval.context._get_approval_config", lambda: {"mode": "manual", **config})
    chat, seen = _Chat(tmp_path, monkeypatch), []

    def answer(data):
        [entry] = gate.list_gateway_approval_authority(chat.key)
        seen.append(({**exec_prompt_authority(), "request_id": data["request_id"]}, entry))
        gate.resolve_gateway_approval(chat.key, "once", request_id=data["request_id"])

    tokens = set_session_vars(platform="telegram", chat_id="123", chat_type="dm", user_id="77", session_key=chat.key)
    gate.register_gateway_notify(chat.key, answer)
    try:
        assert request_elicitation_consent("Send it?", "a form's question", always_ask=True) == "accept"
    finally:
        gate.unregister_gateway_notify(chat.key)
        clear_session_vars(tokens)
    [(expected, entry)] = seen
    assert entry == expected


@pytest.mark.asyncio
async def test_an_attached_clients_yes_files_nothing_and_the_owners_does(tmp_path, monkeypatch):
    """An app attached to the session answers by capability, not as a chat account, so its yes says nothing about who
    gave it. The refusal leaves the prompt open for the owner, and says where to approve."""
    from types import SimpleNamespace

    from gateway.run_turn_runner import TurnRunner
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef
    from persistence.core.errors import AuthorityRefusal
    from tests.fixtures.storage_seed import seed_session
    from tests.gateway.fixtures.storage_handles import storage_handle
    from tests.waiting import async_wait_until

    monkeypatch.setattr("hermes_cli.config.read_host_root_config",
                        lambda: {"gateway": {"owner_reach": {"owner_ids": {"telegram": "77"}}}})
    chat = _Chat(tmp_path / "chat", monkeypatch, admins=())
    store = storage_handle(tmp_path)
    seed_session(store, "s", "telegram")
    epoch = store.runtime.begin_epoch(instance_id="controls")
    store.admissions.admit(epoch=epoch, principal_id="owner", session_id="s", request_id="first",
                           payload={"text": "first"})
    generation = admission_row(store.admissions.claim(epoch=epoch, session_id="s"))["generation"]
    authority = SessionAuthority(SimpleNamespace(), profile_id="p", instance_id="controls", epoch=epoch, persistence=store)
    authority.sessions["s"] = LiveSession(None, chat.key)
    ref = SessionRef("p", "s")
    # Its subject even spells the owner's Telegram id: a client's subject is not a chat account.
    client = SessionActor("77", "p", frozenset({"session:read", "session:approve"}), "a")
    await authority.attach(client, ref)

    async def card(*_args, **_kw):
        return SimpleNamespace(success=True)
    ctx = SimpleNamespace(
        session_id="s", session_key=chat.key, _status_chat_id="123", _status_thread_metadata=None,
        _status_adapter=SimpleNamespace(pause_typing_for_chat=lambda _chat: None, send_exec_approval=card, send=card),
        _loop_for_step=asyncio.get_running_loop(), stream_consumer_holder=[None])
    chat._ask = TurnRunner(SimpleNamespace(session_authority=authority), ctx)._approval_notify_sync
    call = asyncio.create_task(asyncio.to_thread(chat.call))

    shown = []

    async def prompted():
        shown[:] = (await authority.attach(client, ref)).prompts
        return bool(shown)
    await async_wait_until(prompted)
    prompt_id = shown[0]["prompt_id"]
    for actor in (client, replace(client, capabilities=frozenset({"session:read"})), replace(client, transport_id="b")):
        with pytest.raises(AuthorityRefusal) as refused:
            await authority.respond(actor, ref, generation, prompt_id, {"choice": "once"})
        assert refused.value.reason == "permission_denied"
        assert actor is not client or "owner's direct chat" in refused.value.detail
    for everything in (False, True):  # the other host paths: the oldest request, or all of them
        assert gate.resolve_gateway_approval(chat.key, "once", resolve_all=everything) == 0
    assert chat.requests() == [] and not call.done()

    extra = {"allow_admin_from": []}
    assert gate.resolve_gateway_approval_card(chat.key, "once", prompt_id, extra=extra) == 0  # a tap naming nobody
    gate.restrict_gateway_approval_card_to_deny(chat.key, prompt_id, restricted=False)
    assert gate.resolve_gateway_approval_card(chat.key, "once", prompt_id, extra=extra) == 0
    assert gate.resolve_gateway_approval_card(chat.key, "once", prompt_id, actor_id="77", extra=extra) == 1
    assert (await call)["status"] == "filed" and len(chat.requests()) == 1


def test_an_attached_client_can_still_deny(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    chat._ask = lambda data: gate.resolve_gateway_approval(chat.key, "deny", request_id=data["request_id"])
    assert "not approved" in chat.call()["error"] and chat.requests() == []


def test_a_turn_hermes_started_is_not_recorded_as_the_chats_user_asking(tmp_path, monkeypatch):
    monkeypatch.setattr("approval.context.bound_turn_origin", lambda: "kanban_wake")
    chat = _Chat(tmp_path, monkeypatch)
    assert chat.call()["requester"] == "telegram: agent, in a turn started by a Kanban notification"


@pytest.mark.parametrize("mode", ["manual", "off"])
def test_a_refused_call_files_nothing_and_approvals_off_still_asks(tmp_path, monkeypatch, mode):
    monkeypatch.setattr("approval.context._get_approval_mode", lambda: mode)
    chat = _Chat(tmp_path, monkeypatch, answer="deny")
    assert "not filed" in chat.call()["error"]
    assert len(chat.prompts) == 1 and chat.requests() == []


def _cron(monkeypatch):
    return contextlib.nullcontext(), {"cron_session": "1"}


def _worker(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    return contextlib.nullcontext(), {}


def _subagent(monkeypatch):
    from agent.delegation_context import delegated_child_context
    return delegated_child_context("child-1"), {}


@pytest.mark.parametrize("caller,named", [(_cron, "cron job"), (_worker, "kanban worker"), (_subagent, "subagent")])
def test_a_caller_with_nobody_to_ask_is_refused_unasked(tmp_path, monkeypatch, caller, named):
    chat = _Chat(tmp_path, monkeypatch)
    context, session = caller(monkeypatch)
    with context:
        out = chat.call(**session)
    assert named in out["error"] and "Nothing was filed" in out["error"]
    assert chat.prompts == [] and chat.requests() == []


@pytest.mark.asyncio
async def test_the_filed_request_restarts_the_gateway_when_the_turn_ends(tmp_path, monkeypatch):
    """The approval itself proves who asked: no breadcrumb file exists, and the arm must not need one. A turn's slot is
    released twice; the second release must not lose the delivery ack the restart waits for."""
    chat = _Chat(tmp_path, monkeypatch)
    signals = []
    chat.runner.request_restart = lambda **kw: signals.append(kw) or True
    await asyncio.to_thread(chat.call)
    assert signals == []

    generation = chat.runner._begin_session_run_generation(chat.key)
    assert chat.runner._release_running_agent_state(chat.key, run_generation=generation) is True
    arming = set(chat.runner._background_tasks)
    assert chat.runner._release_running_agent_state(chat.key, run_generation=generation) is True
    await asyncio.gather(*chat.runner._background_tasks - arming)  # a second arm, if there is one, cleans up
    assert chat.adapter.acknowledge_response_delivery(chat.key, generation=generation) is True
    await asyncio.gather(*chat.runner._background_tasks)

    assert signals == [{"via_service": True}]
    [request] = chat.requests()
    assert (request.state, request.requester, request.reason) == ("claimed", "Ace (telegram:77)", "load the new config")
    assert "load the new config" in chat.runner.session_store._entries[chat.key].resume_handoff


def test_a_request_from_an_older_runtime_still_loads(tmp_path):
    path = tmp_path / "gateway" / "resume_requests" / "old.submitted.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"kind": "deferred_restart", "request_id": "old", "session_key": "k", "handoff": "h",
                                "boot_id": "1:2", "intent_ts": 1.0, "state": "submitted"}), encoding="utf-8")
    request = DeferredRestartRequest.load(path)
    assert (request.handoff, request.requester, request.reason) == ("h", "", "")
    # It was not approved in this process, so it still needs its breadcrumb.
    assert DeferredRestartCoordinator(tmp_path, boot_id="1:2").arm_for_session(
        "k", consume_breadcrumb=lambda _key: False) == "rejected"


def test_the_guards_refusal_names_the_call_and_both_need_a_supervised_gateway(tmp_path, monkeypatch):
    def refusal():
        return gateway_lifecycle_block(command="hermes gateway restart", env=None, env_type="local",
                                       cwd=str(tmp_path), workdir=None, session_key="k")

    entry = registry.get_entry("gateway_restart")
    monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: True)
    error = json.loads(refusal())["error"]
    assert "gateway_restart(reason=" in error and "separate shell" not in error
    assert entry.check_fn() is True

    monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: False)
    assert refusal() is None and entry.check_fn() is False
