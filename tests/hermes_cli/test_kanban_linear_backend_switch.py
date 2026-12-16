"""Linear backend W2 (t_5d679c8f): ``kanban.backend.boards.<slug>: linear`` on the verb and claim paths.

Synthetic boards and text only, in ``tmp_path``. The transport is an in-memory fake injected as
``hermes_cli.kanban_linear_transport`` (card W1 writes the real module) or through ``linear_gate(build=)``.
No network, no credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
import threading
import types
from pathlib import Path

import pytest
import yaml

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

NS = "synthetic-linear-switch"
LINEAR_CFG = {"team_id": "team-synthetic", "workspace_id": "ws-synthetic", "namespace": NS}
TABLES = ("tasks", "task_comments", "task_links", "task_events", "task_runs")


class FakeLinear:
    """Remote store keyed by remote id. ``faults`` consumed one per send: ok | lost_reply (written, then raise) |
    rewrite (the provider stores other text) | hang (blocks until ``release`` is set, then writes).
    ``read_faults`` one per read: ok | fail (raise)."""

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.sends: list[lo.Revision] = []
        self.faults: list[str] = []
        self.read_faults: list[str] = []
        self.release = threading.Event()
        self.down = False                                             # every read raises while set

    def send(self, rev: lo.Revision):
        self.sends.append(rev)
        fault = self.faults.pop(0) if self.faults else "ok"
        if fault == "hang":
            self.release.wait(30)
        stored = json.loads(json.dumps(rev.payload))
        if fault == "rewrite":
            stored["state"]["title"] = "rewritten by the provider"
        self.store[rev.remote_id] = stored
        if fault == "lost_reply":
            raise ConnectionError("synthetic lost reply")

    def read(self, kind: str, remote_id: str):
        if (self.read_faults.pop(0) if self.read_faults else "ok") == "fail" or self.down:
            raise OSError("synthetic read outage")
        return self.store.get(remote_id)


def _home(tmp_path: Path, monkeypatch, name: str, *, linear: bool, enrol: bool = True, cfg: dict | None = None,
          board: str = "default"):
    root = tmp_path / name
    home = root / ".hermes"
    home.mkdir(parents=True)
    section = {"backend": {"boards": {board: "linear"}}, "linear": {"boards": {board: cfg or LINEAR_CFG}}}
    if linear:
        (home / "config.yaml").write_text(yaml.safe_dump({"kanban": section}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(Path, "home", lambda: root)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    if board != "default":
        kb.create_board(board)
    if linear and enrol:
        with kb.connect_closing(board=board) as conn:
            lo.enroll(conn, NS)
    return home


@pytest.fixture
def fake(monkeypatch):
    transport = FakeLinear()
    module = types.ModuleType("hermes_cli.kanban_linear_transport")
    module.build = lambda enrollment: transport
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_linear_transport", module)
    yield transport
    transport.release.set()


def cli(*argv: str, board: str = "default") -> dict:
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(["--board", board, *argv]))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return {"exit": rc, "stdout": out.getvalue(), "stderr": err.getvalue()}


def _created(step: dict) -> str:
    return re.search(r"t_[0-9a-f]{8}", step["stdout"]).group(0)


def _claim_rejections(tid: str) -> list:
    with kb.connect_closing() as conn:
        return [json.loads(r[0])["reason"] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id", (tid,))]


# --- the verb script, on an unset board and on a linear board ------------------------------------------------------

SCRIPT = (
    ("create", "alpha", "--assignee", "lane-a"),
    ("create", "beta", "--assignee", "lane-a"),
    ("edit", "{a}", "--title", "alpha two", "--body", "* one\r\n* two  "),
    ("comment", "{a}", "first synthetic note"),
    ("assign", "{b}", "lane-b"),
    ("priority", "{a}", "5"),
    ("link", "{a}", "{b}"),
    ("unlink", "{a}", "{b}"),
    ("claim", "{a}"),
    ("block", "{a}", "synthetic wait", "--kind", "deferred", "--until", "+6h"),
    ("unblock", "{a}"),
    ("claim", "{a}"),
    ("complete", "{a}", "--summary", "synthetic done"),
    ("archive", "{b}"),
    ("show", "{a}", "--json"),
)


def _run_script(home: Path) -> tuple[list, dict]:
    ids: dict[str, str] = {}
    steps = []
    for argv in SCRIPT:
        step = cli(*(a.format(**ids) for a in argv))
        if argv[0] == "create":
            ids["ab"[len(ids)]] = _created(step)
        steps.append(step)
    with kb.connect_closing() as conn:
        rows = {t: [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]
                for t in TABLES for cur in [conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]}
    def norm(v):
        if isinstance(v, dict):
            return {k: norm(x) for k, x in v.items()}
        if isinstance(v, list):
            return [norm(x) for x in v]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 1_000_000_000:
            return "<T>"                                              # wall-clock stamps
        if isinstance(v, str):
            for sym, real in ids.items():
                v = v.replace(real, f"<{sym}>")
            v = v.replace(str(home.parent), "<ROOT>")
            v = re.sub(r"\b1[0-9]{9}(\.[0-9]+)?\b", "<T>", v)
            return re.sub(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9:]{5,8}\b", "<DT>", v)
        return v

    out = norm({"steps": steps, "rows": rows})
    for table in ("task_events", "task_runs"):                        # CLOCK_BOOTTIME evidence: presence only
        for row in out["rows"][table]:
            if "boottime" in row:
                row["boottime"] = row["boottime"] is not None
    return out, ids


def test_differential_unset_vs_linear_with_a_perfect_transport(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    unset_home = _home(tmp_path, monkeypatch, "unset", linear=False)
    unset, _ = _run_script(unset_home)
    linear_home = _home(tmp_path, monkeypatch, "linear", linear=True)
    linear, ids = _run_script(linear_home)

    assert [s["exit"] for s in unset["steps"]] == [0] * len(SCRIPT), [s for s in unset["steps"] if s["exit"]]
    assert unset == linear                                            # rows, events, output: identical
    assert not any("linear:" in s["stdout"] + s["stderr"] for s in linear["steps"])
    assert fake.sends                                                 # the linear arm really sent
    with kb.connect_closing() as conn:                                # ...and Linear holds every record
        assert {t: lo.card_state(conn, t) for t in ids.values()} == dict.fromkeys(ids.values(), lo.CONFIRMED)


# --- fault cases: the verb's exit code is unchanged, the card is not claimable ---------------------------------------

def _assert_held(fake: FakeLinear, tid: str, step: dict, expect: str, reason: str) -> None:
    assert step["exit"] == 0, step
    assert step["stdout"].rstrip("\n").splitlines()[-1] == expect, step
    fake.down = True                                                  # still unreachable at claim time
    claim = cli("claim", tid)
    assert claim["exit"] == 1 and reason in claim["stderr"], claim
    assert _claim_rejections(tid)[-1] == reason


def test_lost_reply_leaves_the_card_pending(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "lost", linear=True)
    fake.faults, fake.read_faults = ["lost_reply"], ["ok", "fail"]   # written, reply lost, readback outage
    step = cli("create", "lost reply", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(fake, tid, step, f"linear: pending ({tid}: read_failed)", lo.REFUSE_PENDING)


def test_timeout_is_bounded_and_leaves_the_card_pending(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "timeout", linear=True)
    monkeypatch.setattr(lo, "FLUSH_BUDGET_SECONDS", 0.5)
    fake.faults = ["hang"]
    step = cli("create", "timeout", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(fake, tid, step, "linear: pending (timeout)", lo.REFUSE_PENDING)
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).title == "timeout"             # the local change stands
    fake.release.set()


def test_person_edit_before_send_is_held(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "person", linear=True)
    tid = _created(cli("create", "agent title", "--assignee", "lane-a"))
    (rid, remote), = fake.store.items()
    remote["state"]["title"] = "a person's title"                     # edited in Linear by a person
    step = cli("edit", tid, "--title", "agent title two")
    _assert_held(fake, tid, step, f"linear: conflict ({tid}: person_edit)", lo.REFUSE_CONFLICT)
    assert fake.store[rid]["state"]["title"] == "a person's title"   # nothing sent over it
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).title == "agent title two"


def test_mismatch_after_send_is_held(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "mismatch", linear=True)
    fake.faults = ["rewrite"]
    step = cli("create", "agent text", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(fake, tid, step, f"linear: conflict ({tid}: readback_mismatch)", lo.REFUSE_CONFLICT)


def test_parent_pending_blocks_the_child_claim(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "parent", linear=True)
    parent = _created(cli("create", "parent", "--assignee", "lane-a"))
    child = _created(cli("create", "child", "--assignee", "lane-a"))
    assert cli("link", parent, child)["exit"] == 0                   # flushed: both cards confirmed
    with kb.connect_closing() as conn:                                # a parent change nobody flushed
        kb.edit_task(conn, parent, title="edited behind the verbs")
        assert lo.card_state(conn, child) == lo.CONFIRMED
    fake.down = True
    assert cli("claim", child)["exit"] == 1
    assert _claim_rejections(child)[-1] == lo.REFUSE_PARENT_PENDING


# --- PROPERTY 3c: the receipt is a field of the JSON object (CLI --json and tool results) ----------------------------

def test_json_output_carries_the_receipt_as_a_field(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "json", linear=True)
    fake.down = True
    step = cli("create", "json", "--assignee", "lane-a", "--json")
    payload = json.loads(step["stdout"])                              # stdout is still one JSON document
    assert payload["linear"] == {"status": "pending", "reason": f"{payload['id']}: read_failed"}
    assert "linear:" not in step["stderr"]


def test_tool_result_carries_the_receipt_as_a_field(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401  (registers the kanban tools)

    _home(tmp_path, monkeypatch, "tool", linear=True)
    tid = _created(cli("create", "tool card", "--assignee", "lane-a"))
    fake.down = True
    out = json.loads(registry.dispatch("kanban_comment", {"task_id": tid, "body": "tool note", "board": "default"}))
    assert out["ok"] is True and out["linear"] == {"status": "pending", "reason": f"{tid}: read_failed"}, out


# --- PROPERTY 3b: the cards to flush come from capture, not from argument names --------------------------------------

def test_parent_routed_tool_create_is_flushed(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401

    home = _home(tmp_path, monkeypatch, "routed", linear=True)
    cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    cfg["kanban"]["bare_verb"] = "refuse"                             # no board from a default: routed by parents
    (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    parent = _created(cli("create", "routed parent", "--assignee", "lane-a"))
    sends = len(fake.sends)
    out = json.loads(registry.dispatch("kanban_create", {"title": "routed child", "assignee": "lane-a",
                                                         "parents": [parent], "unhomed": True}))
    assert out.get("ok"), out
    assert "linear" not in out and len(fake.sends) > sends            # the child was sent and confirmed
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, out["task_id"]) == lo.CONFIRMED


def test_idempotent_create_retry_flushes_the_existing_card(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "idem", linear=True)
    argv = ("create", "retry-me", "--assignee", "lane-a", "--idempotency-key", "synthetic-demo")
    fake.down = True
    first = cli(*argv)
    tid = _created(first)
    assert first["stdout"].splitlines()[-1] == f"linear: pending ({tid}: read_failed)"
    fake.down = False                                                 # the transport recovered
    again = cli(*argv)
    assert _created(again) == tid and "linear:" not in again["stdout"], again
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED


# --- PROPERTY 3a: decided from the opened board (aliases followed), not from the selector string ---------------------

def test_retired_alias_cannot_hard_delete_on_the_linear_board(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "alias", linear=True, board="fresh")
    kb.board_aliases_path().write_text(json.dumps({"retired": "fresh"}), encoding="utf-8")
    tid = _created(cli("create", "kept", "--assignee", "lane-a", board="fresh"))
    assert cli("archive", tid, board="retired")["exit"] == 0
    step = cli("archive", "--rm", tid, board="retired")
    assert step["exit"] == 1 and "never hard-deleted" in step["stderr"], step
    with kb.connect_closing(board="fresh") as conn:
        assert kb.get_task(conn, tid) is not None


def test_symlinked_board_file_cannot_hard_delete(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    home = _home(tmp_path, monkeypatch, "symlink", linear=True, board="work", enrol=False)
    db = kb.board_dir("work") / "kanban.db"
    store = home / "store"
    store.mkdir()
    db.rename(store / "work.db")
    db.symlink_to(store / "work.db")
    kb._INITIALIZED_PATHS.clear()
    with kb.connect_closing(board="work") as conn:
        lo.enroll(conn, NS)
    tid = _created(cli("create", "kept", "--assignee", "lane-a", board="work"))
    assert cli("archive", tid, board="work")["exit"] == 0
    step = cli("archive", "--rm", tid, board="work")
    assert step["exit"] == 1 and "never hard-deleted" in step["stderr"], step


# --- B4: no hard delete on a linear board ----------------------------------------------------------------------------

def test_delete_archived_refused_on_linear_only(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "unset-rm", linear=False)
    tid = _created(cli("create", "gone", "--assignee", "lane-a"))
    cli("archive", tid)
    assert cli("archive", "--rm", tid)["exit"] == 0

    _home(tmp_path, monkeypatch, "linear-rm", linear=True)
    tid = _created(cli("create", "kept", "--assignee", "lane-a"))
    cli("archive", tid)
    step = cli("archive", "--rm", tid)
    refusal = [line for line in step["stderr"].splitlines() if line.startswith("kanban:")]
    assert step["exit"] == 1 and len(refusal) == 1 and "never hard-deleted" in refusal[0], step
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid) is not None


# --- B1: linear_gate is the one place that decides -------------------------------------------------------------------

@pytest.mark.parametrize("case", ["unset", "no_linear_section", "incomplete_linear", "not_enrolled", "other_namespace",
                                  "linear"])
def test_linear_gate_decides(tmp_path, monkeypatch, case):
    transport = FakeLinear()
    cfg = {**LINEAR_CFG, "namespace": "another-namespace"} if case == "other_namespace" else \
        {k: v for k, v in LINEAR_CFG.items() if k != "team_id"} if case == "incomplete_linear" else LINEAR_CFG
    home = _home(tmp_path, monkeypatch, case, linear=case != "unset", enrol=case != "not_enrolled", cfg=cfg)
    if case == "no_linear_section":
        (home / "config.yaml").write_text(yaml.safe_dump({"kanban": {"backend": {"boards": {"default": "linear"}}}}),
                                          encoding="utf-8")
    with kb.connect_closing() as conn:
        gate = lo.linear_gate(conn, build=lambda enrollment: transport)
        tid = kb.create_task(conn, title="t", assignee="lane-a")
        claimed = kb.claim_task(conn, tid, linear_out=gate)
    if case == "linear":
        assert gate is not None and gate.transport is transport and claimed is None
    else:
        assert gate is None and claimed is not None


def test_linear_gate_without_a_transport_module_stays_pending(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, "notransport", linear=True)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_linear_transport", None)  # import fails
    step = cli("create", "no transport", "--assignee", "lane-a")
    tid = _created(step)
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == f"linear: pending ({tid}: read_failed)"


# --- PROPERTY 2: outbound state belongs to one enrollment ------------------------------------------------------------

def test_old_confirmations_do_not_mask_a_new_enrollment(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from hermes_cli import kanban_linear_rebuild as rb

    _home(tmp_path, monkeypatch, "reenrol", linear=True)
    tid = _created(cli("create", "first", "--assignee", "lane-a"))
    for n in range(4):                                                # confirmed generations climb
        assert cli("edit", tid, "--title", f"first {n}")["exit"] == 0
    with kb.connect_closing() as conn:
        rb.unenrol(conn, named=[tid])
        assert lo.linear_gate(conn) is None                            # unenrolled: no gate
        lo.enroll(conn, NS)
    fake.down = True
    step = cli("edit", tid, "--title", "after re-enrol")
    assert step["stdout"].splitlines()[-1].startswith("linear: pending ("), step
    assert cli("claim", tid)["exit"] == 1 and _claim_rejections(tid)[-1] == lo.REFUSE_PENDING
    fake.down = False
    assert cli("edit", tid, "--title", "after re-enrol 2")["exit"] == 0
    assert [r.payload["state"]["title"] for r in fake.sends][-1] == "after re-enrol 2"


def test_stale_outbound_tables_refuse_the_gate(tmp_path, monkeypatch, fake):
    _home(tmp_path, monkeypatch, "stale", linear=True)
    with kb.connect_closing() as conn:
        assert lo.linear_gate(conn) is not None
        conn.execute("UPDATE kanban_linear_out_meta SET enrollment_id = 'an-older-enrollment'")
        conn.commit()
        with pytest.raises(lo.LinearOutRefused, match=lo.REFUSE_REPAIR):   # fails closed, never as unset
            lo.linear_gate(conn)


def test_outbound_state_of_no_live_enrollment_fails_closed(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "legacy", linear=True)
    tid = _created(cli("create", "legacy", "--assignee", "lane-a"))
    with kb.connect_closing() as conn:                                 # the OUT schema of the previous prototype
        conn.execute("DROP TABLE kanban_linear_out_meta")
        conn.commit()
        kb.edit_task(conn, tid, title="pending behind the verbs")
    step = cli("claim", tid)
    assert step["exit"] == 1 and lo.REFUSE_REPAIR in step["stderr"], step
    edit = cli("edit", tid, "--title", "edited")
    assert edit["exit"] == 0 and edit["stdout"].splitlines()[-1] == f"linear: pending ({lo.REFUSE_REPAIR})", edit
    assert cli("archive", tid)["exit"] == 0
    assert cli("archive", "--rm", tid)["exit"] == 1                   # never treated as an unset board


def test_enroll_does_not_adopt_unowned_outbound_state(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from hermes_cli import kanban_db_capture as cap

    _home(tmp_path, monkeypatch, "adopt", linear=True)
    tid = _created(cli("create", "old enrollment", "--assignee", "lane-a"))
    with kb.connect_closing() as conn:                                 # the previous unenrol: capture archived only
        assert lo.card_state(conn, tid) == lo.CONFIRMED
        for t in ("kanban_capture_meta", "kanban_capture_dirty", "kanban_capture_retained"):
            conn.execute(f"ALTER TABLE {t} RENAME TO old_{t}")
        for name in cap.CAPTURE_TRIGGERS:
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute("DROP TABLE kanban_linear_out_meta")
        conn.commit()
        with pytest.raises(lo.LinearOutRefused) as exc:
            lo.enroll(conn, NS)
        assert exc.value.code == lo.REFUSE_REPAIR and cap.enrollment(conn) is None


def test_a_flush_never_sends_for_another_enrollment(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from hermes_cli import kanban_linear_rebuild as rb

    _home(tmp_path, monkeypatch, "swap", linear=True)
    tid = _created(cli("create", "workspace a", "--assignee", "lane-a"))
    with kb.connect_closing() as conn:
        gate_a = lo.linear_gate(conn)                                  # built for enrollment A
        rb.unenrol(conn, named=[tid])
        lo.enroll(conn, NS)                                            # enrollment B on the same file
        kb.edit_task(conn, tid, body="workspace b text")
        sends = len(fake.sends)
        out = lo.flush(conn, tid, gate_a.transport, enrollment_id=gate_a.enrollment_id)
        assert out == lo.Outcome(lo.PENDING, "enrollment_changed") and len(fake.sends) == sends
        assert lo.card_state(conn, tid) == lo.PENDING


def test_conflicts_of_a_previous_enrollment_do_not_hold_unenrol(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from hermes_cli import kanban_linear_rebuild as rb

    _home(tmp_path, monkeypatch, "oldconflict", linear=True)
    fake.faults = ["rewrite"]
    tid = _created(cli("create", "conflicted", "--assignee", "lane-a"))
    from hermes_cli import kanban_db_capture as cap

    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.CONFLICT
        rb.unenrol(conn, named=[tid])
        enr = lo.enroll(conn, NS)
        assert lo.card_state(conn, tid) == lo.PENDING                 # a fresh snapshot, no conflict carried over
        _rev, items = cap.read_batch(conn, namespace=NS, enrollment_id=enr.enrollment_id, limit=100000)
        cap.ack(conn, items, namespace=NS, enrollment_id=enr.enrollment_id)
        rb.unenrol(conn)                                                # nothing held: the old conflict went with it


# --- PROPERTY 1: one claim door on every path ------------------------------------------------------------------------

def test_operator_review_claim_goes_through_the_door(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "review", linear=True)
    tid = _created(cli("create", "to review", "--assignee", "lane-a"))
    with kb.connect_closing() as conn:                                 # in review, behind the verbs: never flushed
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
        conn.commit()
    monkeypatch.setattr(kc, "_operator_review_session_ref", lambda: "synthetic-session")
    fake.down = True
    step = cli("claim", tid, "--review")
    assert step["exit"] == 1 and lo.REFUSE_PENDING in step["stderr"], step
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "review"
    fake.down = False                                                  # reachable: the door flushes, then claims
    assert cli("claim", tid, "--review")["exit"] == 0


def test_dispatcher_does_not_claim_a_card_it_cannot_confirm(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "dispatch", linear=True)
    fake.down = True
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="lane-a")   # created behind the verbs: never flushed
        spawned = []
        kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                         board="default")
        assert spawned == [] and kb.get_task(conn, tid).status == "ready"
    assert lo.REFUSE_PENDING in _claim_rejections(tid)


def test_dispatcher_confirms_its_own_wake_and_default_assignment(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    import time as _time

    _home(tmp_path, monkeypatch, "wake", linear=True)
    woken = _created(cli("create", "timed", "--assignee", "lane-a"))
    assert cli("block", woken, "synthetic wait", "--kind", "deferred", "--until", "+1h")["exit"] == 0
    with kb.connect_closing() as conn:
        unassigned = kb.create_task(conn, title="no assignee", assignee=None)
        assert lo.flush(conn, unassigned, fake).status == lo.CONFIRMED
        assert {lo.card_state(conn, t) for t in (woken, unassigned)} == {lo.CONFIRMED}
    real = _time.time
    monkeypatch.setattr(_time, "time", lambda: real() + 2 * 3600)    # past the wake deadline
    spawned = []
    with kb.connect_closing() as conn:
        kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                         board="default", default_assignee="lane-a")
    assert sorted(spawned) == sorted([woken, unassigned]), (_claim_rejections(woken), _claim_rejections(unassigned))


def test_spawn_now_hold_is_reported_not_run_another_way(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from tools import async_delegation_kanban as akb
    from hermes_cli import kanban_db_dispatch as kbd

    _home(tmp_path, monkeypatch, "spawnnow", linear=True, board="delegations")
    monkeypatch.setattr(akb._store, "set_kanban_block", lambda *a, **k: True)
    spawned = []
    fake.down = True
    out = akb.launch_unit(delegation_id="d-synthetic", attempt_id="a-synthetic", profile_home=tmp_path / "ph",
                          profile="lane-a", goal="synthetic goal", cwd=str(tmp_path), session_id=None,
                          spawn_fn=lambda *a, **k: spawned.append(a) or None)
    assert out["ok"] is False and out["paused"] == lo.REFUSE_PENDING and spawned == [], out
    assert out["error"].startswith("SpawnNowLinearHeld"), out
    assert issubclass(kbd.SpawnNowLinearHeld, kbd.SpawnNowPaused)     # the launcher's no-fallback class


# --- Prism round 3 (1bdcf087) ----------------------------------------------------------------------------------------

def test_a_repair_needed_board_is_not_reported_by_a_verb_on_another_board(tmp_path, monkeypatch, fake,
                                                                          all_assignees_spawnable):
    home = _home(tmp_path, monkeypatch, "repair-other", linear=True, board="work")
    tid = _created(cli("create", "on work", "--assignee", "lane-a", board="work"))
    with kb.connect_closing(board="work") as conn:                     # the legacy OUT schema: work needs repair
        conn.execute("DROP TABLE kanban_linear_out_meta")
        conn.commit()
    other = cli("create", "local only", "--assignee", "lane-a", "--json")       # the unset default board
    assert other["exit"] == 0 and "linear" not in json.loads(other["stdout"]), other
    assert "linear:" not in other["stderr"], other
    edit = cli("edit", tid, "--title", "edited", board="work")                # the repair board itself still says so
    assert edit["exit"] == 0 and edit["stdout"].splitlines()[-1] == f"linear: pending ({lo.REFUSE_REPAIR})", edit
    assert home.is_dir()


def test_a_numeric_board_key_does_not_break_writes(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    home = _home(tmp_path, monkeypatch, "numeric", linear=True)
    cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    cfg["kanban"]["backend"]["boards"][123] = "linear"
    (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    step = cli("create", "card", "--assignee", "lane-a")
    assert step["exit"] == 0 and "linear:" not in step["stdout"], step
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, _created(step)) == lo.CONFIRMED and kb.linear_backend_boards() == ["default"]


def test_a_managed_overlay_backend_gates_claim_and_hard_delete(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    home = _home(tmp_path, monkeypatch, "managed", linear=True, enrol=False)
    managed = tmp_path / "managed-scope"
    managed.mkdir()
    (managed / "config.yaml").write_text((home / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")         # the owner YAML says nothing
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    with kb.connect_closing() as conn:
        lo.enroll(conn, NS)
    tid = _created(cli("create", "kept", "--assignee", "lane-a"))
    assert sorted(fake.store) and cli("archive", tid)["exit"] == 0
    step = cli("archive", "--rm", tid)
    assert step["exit"] == 1 and "never hard-deleted" in step["stderr"], step
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid) is not None


def test_a_board_imported_as_a_copy_does_not_reuse_the_source_enrollment(tmp_path, monkeypatch, fake,
                                                                         all_assignees_spawnable):
    import shutil

    home = _home(tmp_path, monkeypatch, "clone", linear=True)
    tid = _created(cli("create", "source card", "--assignee", "lane-a"))
    kb.create_board("copy")
    with kb.connect_closing() as conn, kb.connect_closing(board="copy") as dst:
        src_path, dst_path = lo.board_path(conn), lo.board_path(dst)
    shutil.copyfile(src_path, dst_path)                                 # what export + import as a new board does
    cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    cfg["kanban"]["backend"]["boards"]["copy"] = "linear"
    cfg["kanban"]["linear"]["boards"]["copy"] = LINEAR_CFG              # the source's destination and namespace
    (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    kb._INITIALIZED_PATHS.clear()
    sends = len(fake.sends)
    edit = cli("edit", tid, "--title", "clone title", board="copy")
    assert edit["exit"] == 0 and edit["stdout"].splitlines()[-1] == f"linear: pending ({lo.REFUSE_REPAIR})", edit
    assert len(fake.sends) == sends                                     # nothing sent under the source's issue ids
    assert cli("archive", tid, board="copy")["exit"] == 0
    assert cli("archive", "--rm", tid, board="copy")["exit"] == 1


def test_a_fenced_caller_claim_does_no_pre_claim_flush(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from agent.delegation_context import delegated_child_context

    _home(tmp_path, monkeypatch, "fence", linear=True)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="lane-a")   # behind the verbs: never flushed
    sends = len(fake.sends)
    with delegated_child_context():
        with kb.connect_closing() as conn, pytest.raises(PermissionError):
            kb.gated_claim(conn, tid, kb.claim_task)
    assert len(fake.sends) == sends
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.PENDING and kb.get_task(conn, tid).status == "ready"
