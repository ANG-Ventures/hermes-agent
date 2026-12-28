"""``readdress``: saves held for mem0 (queue rows, window journal) are handed to Hindsight at the write
flip. Real queue file, real local HTTP stores; the rows are held the way an outage and a window hold them."""

import json
import logging
import sqlite3

import pytest

from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0 import readdress, window
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, make, stores  # noqa: F401


def _rows():
    conn = sqlite3.connect(cp.default_queue_path())
    try:
        return conn.execute("SELECT idem_key,kind,status,target,payload FROM capture_queue ORDER BY 1").fetchall()
    finally:
        conn.close()


def _sql(statement, *args):
    conn = sqlite3.connect(cp.default_queue_path(), isolation_level=None)
    conn.execute(statement, args)
    conn.close()


@pytest.fixture
def held(stores, make):  # noqa: F811
    """One save and one turn queued while mem0 is down, two saves journaled by a maintenance window."""
    mem0, hs, home = stores
    p = make(pin_user_id=True)
    mem0.stop()
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10")["queued"] is True
    p.sync_turn("my DNS is AdGuard", "noted", session_id="s")
    window.write_flag(window.window_flag_path(), minutes=5, reason="write flip")
    for text in ("the UPS is a PR3000", "the NAS is at .10"):  # the second is also in the queue
        assert "journaled" in _call(p, "memory_conclude", conclusion=text)["result"]
    p.shutdown()
    return mem0, hs, home


def _line(out, start):
    return next(ln for ln in out.splitlines() if ln.startswith(start))


def test_every_held_save_reaches_hindsight_once(held, make, capsys):  # noqa: F811
    mem0, hs, _ = held
    p = make("hindsight", pin_user_id=True)
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}  # the gap: without the command nothing ever sends them

    assert readdress.main([]) == 0
    out = capsys.readouterr().out
    assert _line(out, "before:") == "before: mem0_queue=2 mem0_journal=2 hindsight_queue=0"
    assert _line(out, "after:") == "after:  mem0_queue=0 mem0_journal=0 hindsight_queue=3"
    assert "moved=3 already_there=1" in out
    assert {r[3] for r in _rows()} == {f"{hs.url}#ace"}

    rows = _rows()
    assert readdress.main([]) == 0 and _rows() == rows  # idempotent
    _drain(p._get_capture_pipeline())
    assert sorted(d["content"] for d in hs.docs.values()) == [
        "the NAS is at .10", "the UPS is a PR3000", "user: my DNS is AdGuard\n\nassistant: noted"]
    assert all(d["timestamp"] for d in hs.docs.values())  # dated when it was said
    assert mem0.rows == {} and {r[2] for r in _rows()} == {"done"}
    # Queue key = document id: a forget finds the write, and a landed save is not queued again.
    assert {r[0] for r in _rows()} == set(hs.docs)
    window._append_journal(window.journal_path(), {
        "user_id": "ace", "agent_id": "apollo", "text": "the UPS is a PR3000", "ts": "2026-12-25T10:00:00Z"})
    assert readdress.main([]) == 0
    assert {r[2] for r in _rows()} == {"done"} and not window.journal_path().exists()


def test_dry_run_counts_per_profile_and_target_and_changes_nothing(held, make, capsys):  # noqa: F811
    _, hs, home = held
    make("hindsight", pin_user_id=True)
    before = _rows(), window.journal_path().read_bytes(), sorted(home.rglob("*"))
    assert readdress.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"profile=apollo(agent_id) from=journal to={hs.url}#ace rows=2" in out
    assert f"profile=apollo(agent_id) from=queue/conclude to={hs.url}#ace rows=1" in out
    assert f"from=queue/turn to={hs.url}#ace rows=1" in out
    assert "before: mem0_queue=2 mem0_journal=2 hindsight_queue=0" in out
    assert "the NAS" not in out and "AdGuard" not in out
    assert (_rows(), window.journal_path().read_bytes(), sorted(home.rglob("*"))) == before


@pytest.mark.parametrize("cfg", [{}, {"recall": "hindsight"}, {"backend": "hindsight", "hindsight_host": "nas"}])
def test_refuses_while_the_profile_is_on_mem0(held, make, capsys, cfg):  # noqa: F811
    make(pin_user_id=True, **cfg)
    before = _rows(), window.journal_path().read_bytes()
    assert readdress.main([]) == 2
    assert "refused" in capsys.readouterr().out
    assert (_rows(), window.journal_path().read_bytes()) == before


def test_start_on_hindsight_logs_one_line_with_the_counts(held, make, caplog):  # noqa: F811
    def lines():
        return [r for r in caplog.records if "still addressed to mem0" in r.getMessage()]
    make(pin_user_id=True)
    assert lines() == []
    make("hindsight", pin_user_id=True, host="")  # the mem0 keys may be gone after the flip
    assert [(r.levelno, r.args) for r in lines()] == [(logging.ERROR, (2, 2))]
    caplog.clear()
    readdress.main([])
    make("hindsight", pin_user_id=True)
    assert lines() == []


def test_a_turn_goes_to_the_bank_of_the_profile_that_queued_it(held, make, capsys):  # noqa: F811
    _, hs, home = held
    other = home / "profiles" / "clanker"
    other.mkdir(parents=True)
    _sql("UPDATE capture_queue SET payload=json_set(payload,'$.home',?) WHERE kind='turn'", str(other))
    make("hindsight", pin_user_id=True)
    cfg = {"backend": "mem0", "hindsight_host": hs.url, "pin_user_id": True}
    (other / ".env").write_text("MEM0_USER_ID=clanker-house\n", encoding="utf-8")

    (other / "mem0.json").write_text(json.dumps(cfg), encoding="utf-8")  # not flipped yet: its turn waits, the rest moves
    assert readdress.main([]) == 1
    out = capsys.readouterr().out
    assert "HELD rows=1 queue/turn: its profile is not on backend hindsight" in out
    assert _line(out, "after:") == "after:  mem0_queue=1 mem0_journal=0 hindsight_queue=2"

    (other / "mem0.json").write_text(json.dumps({**cfg, "backend": "hindsight", "pin_user_id": False}), encoding="utf-8")
    assert readdress.main([]) == 1
    assert "the turn's user is unknown" in capsys.readouterr().out

    (other / "mem0.json").write_text(json.dumps({**cfg, "backend": "hindsight"}), encoding="utf-8")
    assert readdress.main([]) == 0
    assert {(r[1], r[3]) for r in _rows()} == {("conclude", f"{hs.url}#ace"), ("turn", f"{hs.url}#clanker-house")}


def test_a_row_being_sent_and_an_unreadable_entry_stay(held, make, capsys):  # noqa: F811
    _, hs, _ = held
    make("hindsight", pin_user_id=True)
    _sql("UPDATE capture_queue SET status='inflight', leased_until=9e9 WHERE kind='turn'")
    journal = window.journal_path()
    journal.write_bytes(journal.read_bytes() + b'{"user_id": "ace", "te\n')
    assert readdress.main([]) == 1
    out = capsys.readouterr().out
    assert _line(out, "after:") == "after:  mem0_queue=1 mem0_journal=1 hindsight_queue=2"
    assert window.journal_path().read_text(encoding="utf-8-sig") == '{"user_id": "ace", "te\n'
    # A lease that ran out (the process died) no longer holds it.
    _sql("UPDATE capture_queue SET leased_until=1 WHERE status='inflight'")
    window.journal_path().unlink()
    assert readdress.main([]) == 0
    assert [(r[2], r[3]) for r in _rows()] == [("pending", f"{hs.url}#ace")] * 3


def test_a_crash_before_the_journal_is_removed_moves_nothing_twice(held, make, monkeypatch):  # noqa: F811
    make("hindsight", pin_user_id=True)
    window.journal_path().rename(readdress._journal_files()[0])  # as a crashed replay leaves it
    lines = readdress._journal_files()[0].read_bytes()
    assert readdress.main([]) == 0
    rows = _rows()
    window.journal_path().write_bytes(lines)
    assert readdress.main([]) == 0
    assert _rows() == rows and len(rows) == 3 and readdress._journal_lines() == []


def test_a_save_with_a_unicode_line_separator_is_one_entry(held, make):  # noqa: F811
    make("hindsight", pin_user_id=True)
    window._append_journal(window.journal_path(), {
        "user_id": "ace", "agent_id": "apollo", "text": "first\u2028second", "ts": "2026-12-25T10:00:00Z"})
    assert readdress.main([]) == 0
    assert "first\u2028second" in [json.loads(r[4]).get("text") for r in _rows()]


def test_a_save_hindsight_once_rejected_is_queued_again(held, make):  # noqa: F811
    make("hindsight", pin_user_id=True)
    journal = window.journal_path().read_bytes()
    assert readdress.main([]) == 0
    _sql("UPDATE capture_queue SET status='dead', attempts=5")
    window.journal_path().write_bytes(journal)
    assert readdress.main([]) == 0
    assert sorted(r[2] for r in _rows()) == ["dead", "pending", "pending"]  # the turn was not in the journal


def test_rows_for_another_mem0_host_are_not_overlooked(held, make):  # noqa: F811
    _, hs, _ = held
    _sql("UPDATE capture_queue SET target='https://other-mem0.test' WHERE kind='turn'")
    make("hindsight", pin_user_id=True)
    assert readdress.main([]) == 0
    assert {r[3] for r in _rows()} == {f"{hs.url}#ace"}
