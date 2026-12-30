"""memory_update: what the agent sends and is told. The edit itself runs against the real store in mem0-selfhost-deploy
hindsight/e2e/tests/memory_edit.py."""
import json

import pytest

from agent.memory_manager import MemoryManager
from plugins.memory.mem0 import _DEFAULT_DESTRUCTIVE
from tests.agent.test_redact_cards_memory import VISA
from tests.plugins.memory import test_mem0_hindsight_atomic_delete as atomic
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make, store = atomic.stores, atomic.make, atomic.store
EDIT = {"memory_id": "turn", "text": "the NAS is at .11", "reason": "moved"}
ON = {"hindsight_atomic_delete": True, "hindsight_update": True}


@pytest.fixture
def edits(store, stores, monkeypatch):
    """The keyed store with replace and undo: a receipt that names the new document."""
    plain = store.handle

    def handle(method, path, body, params):
        action = body.get("action")
        if action == "history":
            return 200, {"events": [], "memories": {}}
        if action not in ("replace", "undo"):
            return plain(method, path, body, params)
        store.actions.append(body)
        if action in store.replies:
            return store.replies[action]
        store.receipts[body["operation_key"]] = dict(
            action=action, operation_key=body["operation_key"], generation=body["generation"], stored=True, facts=2, erased=False,
            queued_dropped=0, id="turn", document_id="turn", fact_ids=["a", "b"], successor="new", actor=body["actor"])
        store.snapshot["edited_into"] = "new"
        if action == "undo":
            del store.snapshot["edited_into"]
        return store.replies.get("after") or (200, store.receipts[body["operation_key"]])

    monkeypatch.setattr(stores[1], "handle", handle)
    return store


def tools(p):
    return {s["name"] for s in p.get_tool_schemas()}


@pytest.mark.parametrize("config", [{}, {"hindsight_atomic_delete": True}, {"hindsight_update": True},
                                    {**ON, "destructive_tools_enabled": False}, {**ON, "read_only": True}, {**ON, "hindsight_update": "true"}])
def test_off_unless_every_switch_is_on(edits, make, config):
    p = make("hindsight", **config)
    assert "memory_update" not in tools(p)
    assert "error" in _call(p, "memory_update", **EDIT) and not edits.actions


def test_an_edit_sends_one_keyed_change_and_a_restore_undoes_it(edits, make):
    p = make("hindsight", **ON)
    assert "memory_update" in tools(p)
    out = _call(p, "memory_update", **EDIT)
    assert out["results"] == [{"id": "turn", "outcome": "updated", "new_id": "new", "facts": 2}] and out["updated"] == 1
    sent = edits.actions[-1]
    assert (sent["action"], sent["text"], sent["actor"], sent["reason"]) == ("replace", EDIT["text"], "apollo", "moved")
    assert sent["generation"] == "present:v1" and set(sent["metadata"]) <= {"dedup_hash", "owner_rule_source", "source_session_id"}
    back = _call(p, "memory_forget", memory_id="turn", restore=True)
    assert (back["result"], back["hidden_id"]) == ("restored", "new")
    assert edits.verbs() == ["inspect", "replace", "inspect", "undo"]
    # Counted as forgets, and no text is kept here.
    rows = _ledger(p._hermes_home())
    assert [(r["op"], r["budget"], r["outcome"]) for r in rows] == [
        ("update", "forget", "sent"), ("update", "forget", "ok"), ("restore", "forget", "sent"), ("restore", "forget", "ok")]
    assert EDIT["text"] not in p._ledger_path().read_text() and p._velocity_count("forget") == 2


def test_the_hourly_forget_cap_holds_edits(edits, make):
    p = make("hindsight", **ON, max_forget_per_hour=1)
    assert _DEFAULT_DESTRUCTIVE["max_forget_per_hour"] > 1
    assert _call(p, "memory_update", **EDIT)["updated"] == 1
    assert "limit reached" in _call(p, "memory_update", **EDIT)["error"] and edits.verbs().count("replace") == 1


@pytest.mark.parametrize("change", [{"text": "  "}, {"text": "x" * 3001}, {"text": "the key is ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2}, {"reason": ""},
                                    {"memory_id": ["turn"]}, {"memory_ids": ["turn", "other"]}])
def test_a_bad_or_secret_text_never_leaves(edits, make, change):
    p = make("hindsight", **ON)
    out = _call(p, "memory_update", **{**EDIT, **change})
    assert out["error"].startswith("not applied") and "ghp_" not in out["error"] and not edits.actions and not p._ledger_path().exists()


@pytest.mark.parametrize("change", [
    {"text": "see https://example.invalid/doc?X-Amz-Signature=" + "0123456789abcdef" * 4}, {"text": "the header is Bearer " + "a1B2c3D4" * 4},
    {"text": f"the work card is {VISA} now"}, {"text": VISA}, {"reason": VISA},
    {"text": "data:text/plain,see https://example.invalid/doc?X-Amz-Signature=" + "0123456789abcdef" * 4}, {"reason": "moved to https://bob:hunter2hunter2@example.invalid/x"}])
def test_the_manager_refuses_an_edit_it_would_mask(edits, make, change):
    """Masked, the text would replace the old one as "[redacted]"."""
    p, manager = make("hindsight", **ON), MemoryManager()
    manager.add_provider(p)
    out = json.loads(manager.handle_tool_call("memory_update", {**EDIT, **change}))
    assert out["error"].startswith("not applied") and not edits.actions
    assert json.loads(manager.handle_tool_call("memory_update", dict(EDIT)))["updated"] == 1


def test_a_read_only_profile_reads_the_history_and_nothing_else_of_the_route(edits, make):
    client = make("hindsight", **ON, read_only=True)._get_client()
    client.history("turn")
    with pytest.raises(PermissionError):
        client._request("POST", "/ext/fleet/memory-change", body={"id": "turn", "action": "inspect"})


@pytest.mark.parametrize("reply,told", [
    ((409, {"reason": "nothing", "detail": "x"}), "no live text to edit"),
    ((409, {"reason": "several", "detail": "x"}), "whole conversation turn"),
    ((409, {"reason": "instant", "detail": "x"}), "searchable at once"),
    ((400, {"detail": "invalid memory action"}), "cannot edit a memory yet")])
def test_a_refusal_is_told_and_not_repeated(edits, make, reply, told):
    edits.replies["replace"] = reply
    out = _call(make("hindsight", **ON), "memory_update", **EDIT)
    assert out["error"].startswith("not applied") and told in out["error"] and edits.verbs() == ["inspect", "replace"]


def test_a_lost_answer_is_looked_up_by_its_key(edits, make):
    edits.replies["after"] = (504, {"detail": "unknown"})
    out = _call(make("hindsight", **ON), "memory_update", **EDIT)
    assert out["results"][0]["new_id"] == "new" and edits.verbs() == ["inspect", "replace", "receipt"]


def test_without_the_switch_a_restore_does_not_undo(edits, make):
    edits.snapshot["edited_into"] = "new"
    _call(make("hindsight", hindsight_atomic_delete=True), "memory_forget", memory_id="turn", restore=True)
    assert edits.verbs() == ["inspect", "restore"]
