"""A session comes to a computer and its conversation takes longer to put in than the lease lasts (card t_18e13334)."""
import json
from types import SimpleNamespace

import pytest

from fabric.lease import STOP_AFTER_S
from fabric.sync import granted
from persistence.sqlite.admin import moved_import
from persistence_assembly import open_persistence, open_profile_repair, profile_scope
from tests.fabric.test_session_host import CHAT, SID, grant, process
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.mark.parametrize("moved", [False, True])
def test_a_pull_longer_than_the_lease_keeps_the_grant_renewed_and_the_turn_runs(tmp_path, monkeypatch, moved):
    """a0bcdb79a292: a chat of 4,000 messages takes 47 to 69 s to put in, and a session stops 45 s after its last
    renewal. The import here writes one message a step and 10 s pass between two; the lease thread's round goes on.
    Until it is in, the grants file and the holder see nothing of the new grant. A chat that moved meanwhile runs no turn."""
    there = tmp_path / "there"
    there.mkdir()
    with open_persistence(profile_scope(home=there)) as store:
        seed_session(store, SID, "cli")
        seed_messages(store, SID, *({"role": ("user", "assistant")[n % 2], "content": f"m{n}"} for n in range(10)))
    copy = open_profile_repair(profile_scope(home=there), read_only=True).export_session_for_move(SID)
    (tmp_path / "fabric" / "grants").mkdir(parents=True)
    (tmp_path / "fabric" / "grants" / "p1.json").write_text(json.dumps({SID: grant("host-a", 1)}))
    here, at, seen, renewed, ran = process(tmp_path), [100.0], [], [], []

    def coordinator(path, body):
        if path == "/session/renew":
            renewed.append(at[0])
            return {"v": 1, "coordinator_epoch": 1, "answers": [
                {"session_id": SID, "result": "moved", "epoch": 4} if moved else
                {"session_id": SID, "result": "renewed", "grant": shown} for shown in body["grants"]]}
        return {}

    def ten_seconds(_s):
        at[0] += 10
        here.lease_tick()
        here.tick(hold=True)
        seen.append((granted(tmp_path / "fabric" / "grants")(SID)["epoch"], here.lease.grant(SID)))

    def request(op, **fields):
        here.link.asked.append((op, fields))
        return {"success": True, "held": {hold["grant"]["session_id"]: "" for hold in fields.get("action", {}).get("holds", ())}}

    class Agent:
        def run_conversation(self, user_message, conversation_history):
            ran.append([row["content"] for row in conversation_history])
            return {"final_response": "hi", "completed": True}
    monkeypatch.setattr(here.lease, "_clock", lambda: at[0])
    monkeypatch.setattr(here.lease, "_renewed_at", at[0])
    monkeypatch.setattr(here.lease, "_post", coordinator)
    monkeypatch.setattr(here.holder, "_clock", lambda: at[0])
    monkeypatch.setattr(here.holder, "_answered_at", at[0])
    monkeypatch.setattr(here.link, "request", request)
    monkeypatch.setattr(here, "_central", lambda name, _sid: [] if name == "tails" else {**copy, "position": {"epoch": 2}})
    monkeypatch.setattr(here, "_agent", lambda *_a: Agent())
    monkeypatch.setattr(moved_import, "STEP_S", 0)
    monkeypatch.setattr(moved_import, "time", SimpleNamespace(
        monotonic=moved_import.time.monotonic, time=moved_import.time.time, sleep=ten_seconds))
    here.turn({"session_id": SID, "grant": grant("host-a", 3), "turn": "t1", "message": "hello", "chat": CHAT})
    assert at[0] - 100 > STOP_AFTER_S and renewed and seen == [(1, None)] * len(seen)
    done = here.link.asked[-1][1]["result"]
    assert granted(tmp_path / "fabric" / "grants")(SID)["epoch"] == 3
    if moved:
        assert done["failed"] and "did not take" in done["error"] and ran == []
    else:
        assert done.get("completed") is True, done
        assert ran == [[f"m{n}" for n in range(10)]]
