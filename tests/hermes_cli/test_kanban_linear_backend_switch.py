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
import time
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
    ``read_faults`` one per read: ok | fail (raise). H1: like the real transport, a card's description is stored
    without the local ``origin:`` header and a read hands it back under the card's CURRENT local header (an echo of the
    sent payload, header included, was a wrong contract: Linear never holds the header)."""

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.sends: list[lo.Revision] = []
        self.faults: list[str] = []
        self.read_faults: list[str] = []
        self.release = threading.Event()
        self.down = False                                             # every read raises while set
        self.cards: dict[str, str] = {}

    def bind(self, conn):
        return self

    def observe_native(self, iid):
        if self.down:
            raise OSError("synthetic read outage")
        return types.SimpleNamespace(complete=True, blocked_by=(),
                                     state_name=self.store[iid]["state"]["status"].capitalize())

    def send(self, rev: lo.Revision):
        self.sends.append(rev)
        fault = self.faults.pop(0) if self.faults else "ok"
        if fault == "hang":
            self.release.wait(30)
        stored = json.loads(json.dumps(rev.payload))
        if rev.kind == "card" and "body" in (stored.get("state") or {}):
            stored["state"]["body"] = lo.split_body(stored["state"]["body"])[1]
            self.cards[rev.remote_id] = rev.key
        if fault == "rewrite":
            stored["state"]["title"] = "rewritten by the provider"
        self.store[rev.remote_id] = stored
        if fault == "lost_reply":
            raise ConnectionError("synthetic lost reply")

    def read(self, kind: str, remote_id: str):
        if (self.read_faults.pop(0) if self.read_faults else "ok") == "fail" or self.down:
            raise OSError("synthetic read outage")
        stored = self.store.get(remote_id)
        if remote_id not in self.cards or stored is None:
            return stored
        with kb.connect_closing() as conn:
            row = conn.execute("SELECT body FROM tasks WHERE id = ?", (self.cards[remote_id],)).fetchone()
        stored = json.loads(json.dumps(stored))
        stored["state"]["body"] = lo.split_body(row[0] if row else "")[0] + (stored["state"]["body"] or "")
        return stored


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
    module.linear_id = lambda rid: rid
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
            row.pop("line_id", None)                                  # random, one per event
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


def test_a_returned_card_id_is_not_a_reason_to_flush(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    """W3 round 1, property 2 (a6267fe9e15f, 58a361081866): an idempotent create that changed nothing and a read-only
    tool naming a pending card send nothing and return no receipt; the claim door confirms the card first."""
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401

    _home(tmp_path, monkeypatch, "idem", linear=True)
    argv = ("create", "retry-me", "--assignee", "lane-a", "--idempotency-key", "synthetic-demo")
    fake.down = True
    first = cli(*argv)
    tid = _created(first)
    assert first["stdout"].splitlines()[-1] == f"linear: pending ({tid}: read_failed)"
    fake.down = False                                                 # the transport recovered
    sends = len(fake.sends)
    again = cli(*argv)
    assert _created(again) == tid and "linear:" not in again["stdout"], again
    out = json.loads(registry.dispatch("kanban_attachments", {"task_id": tid, "board": "default"}))
    assert "linear" not in out, out
    assert len(fake.sends) == sends                                   # neither the retry nor the listing sent
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.PENDING
    assert cli("claim", tid)["exit"] == 0                             # the door confirms it, then claims
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED and len(fake.sends) > sends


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
        if case in ("no_linear_section", "incomplete_linear", "other_namespace"):
            # the FILE carries an owner row: a config that no longer describes it is repair, never an unset board
            with pytest.raises(lo.LinearOutRefused) as exc:
                lo.linear_gate(conn, build=lambda enrollment: transport)
            assert exc.value.code == lo.REFUSE_REPAIR
            return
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
        result = kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                                  board="default")
        assert result.claim_refusals == {tid: lo.REFUSE_PENDING}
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


# --- W3 cut 1 (t_c373b737): the board FILE says it is a Linear board ------------------------------------------------

def _second_path(name: str, to: str) -> None:
    """Board ``name`` (sorts before ``to``) whose kanban.db is a symlink to ``to``'s file: a second path, one file."""
    kb.create_board(name)
    alias = kb.board_dir(name) / "kanban.db"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{alias}{suffix}").unlink(missing_ok=True)
    alias.symlink_to(kb.board_dir(to) / "kanban.db")
    kb._INITIALIZED_PATHS.clear()


def test_a_second_path_to_an_enrolled_file_runs_as_the_linear_board(tmp_path, monkeypatch, fake,
                                                                     all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "second", linear=True, board="work")
    _second_path("aaa", "work")                                         # first match by file identity: aaa, no config
    kept = _created(cli("create", "kept", "--assignee", "lane-a", board="work"))
    assert cli("archive", kept, board="aaa")["exit"] == 0
    step = cli("archive", "--rm", kept, board="aaa")
    assert step["exit"] == 1 and "never hard-deleted" in step["stderr"], step
    fake.down = True
    held = _created(cli("create", "held", "--assignee", "lane-a", board="work"))
    claim = cli("claim", held, board="aaa")
    assert claim["exit"] == 1 and lo.REFUSE_PENDING in claim["stderr"], claim
    with kb.connect_closing(board="work") as conn:
        assert kb.get_task(conn, kept) is not None and kb.get_task(conn, held).status == "ready"


def _copy_board(home: Path, src: str = "default", dst: str = "copy", *, configure: bool = True) -> None:
    """Export + import as a new board: the file copied byte for byte, configured with the same namespace/team/ws
    (``configure=False``: the copy is named nowhere in the config)."""
    import shutil

    kb.create_board(dst)
    with kb.connect_closing(board=src) as conn, kb.connect_closing(board=dst) as other:
        src_path, dst_path = lo.board_path(conn), lo.board_path(other)
    shutil.copyfile(src_path, dst_path)
    if configure:
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
        cfg["kanban"]["backend"]["boards"][dst] = "linear"
        cfg["kanban"]["linear"]["boards"][dst] = LINEAR_CFG
        (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    kb._INITIALIZED_PATHS.clear()


def test_an_imported_copy_needs_repair_and_the_source_keeps_working(tmp_path, monkeypatch, fake,
                                                                     all_assignees_spawnable):
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401

    home = _home(tmp_path, monkeypatch, "copy-all", linear=True)
    tid = _created(cli("create", "source card", "--assignee", "lane-a"))
    other = _created(cli("create", "source other", "--assignee", "lane-a"))
    _copy_board(home)
    sends = len(fake.sends)
    repair = f"linear: pending ({lo.REFUSE_REPAIR})"
    for argv in (("edit", tid, "--title", "copy title"), ("comment", tid, "copy note"), ("priority", tid, "7"),
                 ("assign", tid, "lane-b"), ("link", tid, other), ("unlink", tid, other),
                 ("schedule", tid, "copy wait", "--at", "{at}"), ("unblock", tid), ("block", tid, "copy block", "--kind", "deferred", "--until", "+6h"),
                 ("archive", other)):
        step = cli(*(a.format(at=int(time.time()) + 3600) for a in argv), board="copy")
        assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == repair, (argv, step)
    claim = cli("claim", tid, board="copy")
    assert claim["exit"] == 1 and lo.REFUSE_REPAIR in claim["stderr"], claim
    assert cli("archive", "--rm", other, board="copy")["exit"] == 1
    tool = json.loads(registry.dispatch("kanban_comment", {"task_id": tid, "body": "copy tool", "board": "copy"}))
    assert tool["linear"] == {"status": "pending", "reason": lo.REFUSE_REPAIR}, tool
    requests = []
    with kb.scoped_current_board("copy"):
        rc = kc._cmd_linear_sync(argparse.Namespace(rebuild=False), post=lambda *a, **k: requests.append(a) or {},
                                 token_source=lambda: "token-synthetic")
    assert rc == 2 and requests == []
    assert len(fake.sends) == sends                                     # nothing sent for the copy
    # the source: works, and none of its receipts mention the copy (the copy holds the same card ids)
    for argv in (("edit", tid, "--title", "source two"), ("comment", tid, "source note"), ("priority", tid, "3")):
        step = cli(*argv)
        assert step["exit"] == 0 and "linear:" not in step["stdout"] + step["stderr"], (argv, step)
    out = json.loads(registry.dispatch("kanban_comment", {"task_id": tid, "body": "source tool", "board": "default"}))
    assert out["ok"] is True and "linear" not in out, out
    assert cli("claim", tid)["exit"] == 0
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED


def test_an_unconfigured_copy_still_reports_repair(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    """The copy is named nowhere in the config: its FILE still carries the owner row, so the verb's target mark
    reports it, the claim is refused and nothing is sent."""
    home = _home(tmp_path, monkeypatch, "copy-bare", linear=True)
    tid = _created(cli("create", "source card", "--assignee", "lane-a"))
    _copy_board(home, configure=False)
    sends = len(fake.sends)
    step = cli("edit", tid, "--title", "copy title", board="copy")
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == f"linear: pending ({lo.REFUSE_REPAIR})", step
    claim = cli("claim", tid, board="copy")
    assert claim["exit"] == 1 and lo.REFUSE_REPAIR in claim["stderr"], claim
    assert len(fake.sends) == sends


def test_enroll_refuses_a_file_whose_owner_row_names_another_board(tmp_path, monkeypatch, fake):
    home = _home(tmp_path, monkeypatch, "enrol-other", linear=True)
    _copy_board(home)
    with kb.connect_closing(board="copy") as conn:
        with pytest.raises(lo.LinearOutRefused) as exc:
            lo.enroll(conn, NS, board="copy")
    assert exc.value.code == lo.REFUSE_REPAIR and "'default', not 'copy'" in str(exc.value)


# --- W3 cut 2: every verb and every tool goes through the wrapper ----------------------------------------------------

def test_schedule_reopen_request_review_and_the_review_tools_flush(tmp_path, monkeypatch, fake,
                                                                   all_assignees_spawnable):
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401

    from hermes_cli import kanban_identity
    from hermes_cli.kanban_review_schema import REQUIRED_REVIEW_LENSES

    _home(tmp_path, monkeypatch, "verbs", linear=True)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")                    # the operator, in a chat session
    monkeypatch.setenv("HERMES_SESSION_ID", "20261216_120000_chat")
    monkeypatch.setattr(kanban_identity, "_runs_under_operator_gateway", lambda name: True)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(var, raising=False)
    a = _created(cli("create", "scheduled", "--assignee", "lane-a"))
    b = _created(cli("create", "reviewed", "--assignee", "lane-a"))
    c = _created(cli("create", "tool reviewed", "--assignee", "lane-a"))
    for card in (b, c):
        assert cli("claim", card)["exit"] == 0
    fake.down = True

    def pending(card: str) -> str:
        return f"linear: pending ({card}: read_failed)"

    step = cli("schedule", a, "synthetic wait", "--at", str(int(time.time()) + 3600))
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == pending(a), step
    step = cli("request-review", b, "--summary", "synthetic review")
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == pending(b), step
    assert cli("unblock", a)["exit"] == 0 and cli("complete", a, "--summary", "synthetic done")["exit"] == 0
    step = cli("reopen", a, "synthetic false completion")
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == pending(a), step
    out = json.loads(registry.dispatch("kanban_request_review", {"task_id": c, "summary": "tool review",
                                                                 "reviewer": "human", "board": "default"}))
    assert out.get("linear", {}).get("status") == "pending", out
    with kb.connect_closing() as conn:
        status = kb.get_task(conn, c).status
    assert status == "review", status
    coverage = {"lenses": dict.fromkeys(REQUIRED_REVIEW_LENSES, "done"), "findings": 1, "items": ["F1 synthetic"],
                "review_minutes": 5, "batch_id": "synthetic-r1", "head_sha": "0" * 40}
    out = json.loads(registry.dispatch("kanban_request_changes", {"task_id": c, "reason": "synthetic changes",
                                                                  "coverage": coverage, "board": "default"}))
    assert out.get("ok") and out.get("linear", {}).get("status") == "pending", out
    fake.down = False
    assert cli("edit", a, "--title", "recovered")["exit"] == 0
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, a) == lo.CONFIRMED


def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _minimal_argv(parser: argparse.ArgumentParser) -> list[str]:
    """The fewest arguments ``parser`` accepts: one value per required positional/option (a choice when it has
    choices), and the first sub-verb of a nested sub-parser, filled the same way."""
    argv: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            name, sub = next(iter(action.choices.items()))
            return argv + [name, *_minimal_argv(sub)]
        if action.option_strings:
            if action.required:
                argv += [action.option_strings[0], str(next(iter(action.choices)) if action.choices else
                                                       "1" if action.type is int else "x")]
            continue
        if action.nargs in ("?", "*", argparse.REMAINDER) or action.dest == "help":
            continue
        argv.append(str(next(iter(action.choices))) if action.choices else "1" if action.type is int else "t_00000000")
    return argv


def test_every_cli_subcommand_goes_through_the_linear_wrapper(tmp_path, monkeypatch):
    """No verb list: each subcommand the parser knows reaches its handler only through the wrapper (a new verb is
    wrapped the day it is added). The handlers are recorders; the wrapper's mark is a spy."""
    _home(tmp_path, monkeypatch, "enumerate", linear=False)
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    actions = sorted(_subparsers(parser).choices)
    ran: list[str] = []
    marked: list[str] = []
    monkeypatch.setattr(kc, "_HANDLERS", {a: (lambda args, a=a: ran.append(a) or 0) for a in kc._HANDLERS})
    monkeypatch.setattr(kb, "linear_backend_configured", lambda: True)
    monkeypatch.setattr(lo, "verb_marks", lambda *target: marked.append(list(ran)) or [])
    # filesystem/git-only verbs with no board record (the documented dispatch before any board is opened)
    unrecorded = {"boards", "repair", "clone", "base-check", "coordinator"}
    # linear-watch never ends and writes no board: its linear-sync children go through the wrapper. comment-archive touches
    # only comments of cards Linear does not hold, and must compare --db before anything opens a board; the mark opens one.
    # linear-off, linear-on and linear-status write no card, and must not wait for a request to Linear before they start.
    unmarked = {"linear-watch", "comment-archive", *kc._LINEAR_SWITCH}
    missed = []
    for action in actions:
        ran.clear(), marked.clear()
        argv = ["--board", "default", action, *_minimal_argv(_subparsers(parser).choices[action])]
        if action in kc._REMOVED_WITHOUT:   # only the form with this flag is left
            argv.append("--" + kc._REMOVED_WITHOUT[action][0].replace("_", "-"))
        err = io.StringIO()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                kc.kanban_command(parser.parse_args(argv))
        except SystemExit:
            pass
        if action in unrecorded:
            assert action not in kc._HANDLERS and ran == [], action
        elif not (ran == [action] and marked == ([] if action in unmarked else [[]])):   # once, before the handler ran
            missed.append((action, argv, list(ran), list(marked), err.getvalue()[-300:]))
    assert missed == []
    assert set(kc._HANDLERS) <= set(actions) | {"ls", "update", "diag"}


def test_every_kanban_tool_goes_through_the_linear_wrapper():
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401

    names = registry.get_tool_names_for_toolset("kanban")
    assert {"kanban_request_review", "kanban_request_changes", "kanban_show", "kanban_heartbeat"} <= set(names)
    for name in names:
        assert getattr(registry.get_entry(name).handler, "_linear_wrapped", False), name


# --- W3 cut 3: conflicts first ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("door", ["cli", "dispatcher"])
def test_a_pending_child_under_a_conflicted_parent_sends_nothing(tmp_path, monkeypatch, fake, all_assignees_spawnable,
                                                                 door):
    _home(tmp_path, monkeypatch, f"conflict-{door}", linear=True)
    parent = _created(cli("create", "parent", "--assignee", "lane-a"))
    child = _created(cli("create", "child", "--assignee", "lane-a"))
    assert cli("link", parent, child)["exit"] == 0
    assert cli("claim", parent)["exit"] == 0 and cli("complete", parent, "--summary", "done")["exit"] == 0
    fake.faults = ["rewrite"]                                           # the parent's readback differs: conflict
    assert cli("edit", parent, "--title", "parent two")["stdout"].splitlines()[-1].startswith("linear: conflict")
    with kb.connect_closing() as conn:
        kb.edit_task(conn, child, title="child edited behind the verbs")     # the child is pending
        assert (lo.card_state(conn, parent), lo.card_state(conn, child)) == (lo.CONFLICT, lo.PENDING)
    sends = len(fake.sends)
    if door == "cli":
        step = cli("claim", child)
        assert step["exit"] == 1 and lo.REFUSE_PARENT_CONFLICT in step["stderr"], step
    else:
        spawned = []
        with kb.connect_closing() as conn:
            kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                             board="default")
        assert child not in spawned
    assert len(fake.sends) == sends                                      # no flush was started for the child
    assert _claim_rejections(child)[-1] == lo.REFUSE_PARENT_CONFLICT
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, child) == lo.PENDING and kb.get_task(conn, child).status == "ready"


# --- W3 round 1, property 1: one local send decision, before any network call ----------------------------------------

def test_a_held_card_is_never_sent_and_binds_no_transport(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    """e0cda7166998 + 6f0d26b050a8: a dispatch tick through the CLI wrapper wakes a child under a conflicted parent;
    the door refuses it and the wrapper sends nothing for it. A verb on that child reports the conflict with no
    transport bound (the viewer request is the network call)."""
    import time as _time

    binds = []
    module = sys.modules["hermes_cli.kanban_linear_transport"]

    class Spy:
        def bind(self, conn):
            binds.append(1)
            return fake
    module.build = lambda enrollment: Spy()
    _home(tmp_path, monkeypatch, "held", linear=True)
    parent = _created(cli("create", "parent", "--assignee", "lane-a"))
    child = _created(cli("create", "child", "--assignee", "lane-a"))
    solo = _created(cli("create", "solo", "--assignee", "lane-a"))
    assert cli("link", parent, child)["exit"] == 0
    assert cli("claim", parent)["exit"] == 0 and cli("complete", parent, "--summary", "done")["exit"] == 0
    assert cli("block", child, "synthetic wait", "--kind", "deferred", "--until", "+1h")["exit"] == 0
    fake.faults = ["rewrite"]
    assert cli("edit", parent, "--title", "parent two")["stdout"].splitlines()[-1].startswith("linear: conflict")
    with kb.connect_closing() as conn:
        assert (lo.card_state(conn, child), lo.card_state(conn, solo)) == (lo.CONFIRMED, lo.CONFIRMED)
    sends = len(fake.sends)
    real = _time.time
    monkeypatch.setattr(_time, "time", lambda: real() + 2 * 3600)    # past the child's wake
    spawned = []

    def tick(args):
        with kb.connect_closing() as conn:
            kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                             board="default")
        return 0
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert kc._run_linear_verb("dispatch", argparse.Namespace(json=False), tick) == 0
    assert solo in spawned and child not in spawned
    assert _claim_rejections(child)[-1] == lo.REFUSE_PARENT_CONFLICT
    assert out.getvalue().splitlines()[-1] == f"linear: conflict ({child}: {lo.REFUSE_PARENT_CONFLICT})", out.getvalue()
    bound = len(binds)
    step = cli("edit", child, "--title", "child two")                 # only the held child is dirty: nothing bound
    assert step["stdout"].splitlines()[-1] == f"linear: conflict ({child}: {lo.REFUSE_PARENT_CONFLICT})", step
    assert len(binds) == bound
    assert len(fake.sends) > sends                                    # the tick did send (solo's claim)...
    assert not [r for r in fake.sends[sends:] if child in r.key.split(">")]   # ...and nothing of the child
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, child) == lo.PENDING


# --- W3 round 2, property 4: the hold is decided at send time, for the card the revision writes to -------------------

def _sequential_ids(monkeypatch) -> None:
    """Card ids in creation order (``t_00000001``...): a flush batch runs in id order, so the parent goes first."""
    ids = iter(range(1, 1000))
    monkeypatch.setattr(kb, "_new_task_id", lambda: f"t_{next(ids):08x}")


def _remote_card(fake: FakeLinear, tid: str) -> dict:
    with kb.connect_closing() as conn:
        rid = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?",
                           (tid,)).fetchone()[0]
    return fake.store[rid]


def test_a_conflict_found_earlier_in_the_batch_stops_the_childs_send(tmp_path, monkeypatch, fake,
                                                                    all_assignees_spawnable):
    """22c055f941a2: ``complete`` promotes the child; the same batch records the parent's person edit first, and
    the child's newer revision is not sent."""
    _home(tmp_path, monkeypatch, "batch", linear=True)
    _sequential_ids(monkeypatch)
    parent = _created(cli("create", "parent", "--assignee", "lane-a"))
    child = _created(cli("create", "child", "--assignee", "lane-a", "--parent", parent))
    assert cli("claim", parent)["exit"] == 0
    with kb.connect_closing() as conn:
        assert (lo.card_state(conn, parent), lo.card_state(conn, child)) == (lo.CONFIRMED, lo.CONFIRMED)
        assert kb.get_task(conn, child).status == "todo"
    _remote_card(fake, parent)["state"]["title"] = "a person's title"     # edited in Linear by a person
    child_before = json.loads(json.dumps(_remote_card(fake, child)))
    sends = len(fake.sends)
    step = cli("complete", parent, "--summary", "done")
    assert step["exit"] == 0, step
    assert step["stdout"].splitlines()[-1].startswith("linear: conflict"), step
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, child).status == "ready"                 # promoted locally
        assert (lo.card_state(conn, parent), lo.card_state(conn, child)) == (lo.CONFLICT, lo.PENDING)
    assert not [r for r in fake.sends[sends:] if child in r.key.split(">")]  # nothing of the child was sent
    assert _remote_card(fake, child) == child_before


def test_a_healthy_parents_link_cannot_publish_a_held_child(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    """a3ce2d5af7fa: create a child of a conflicted parent P and a healthy parent Q; Q's link writes the child's
    issue record, so it is not sent and the child's issue is never created."""
    _home(tmp_path, monkeypatch, "linkdest", linear=True)
    _sequential_ids(monkeypatch)
    held = _created(cli("create", "held parent", "--assignee", "lane-a"))
    healthy = _created(cli("create", "healthy parent", "--assignee", "lane-a"))
    _remote_card(fake, held)["state"]["title"] = "a person's title"
    assert cli("edit", held, "--title", "agent two")["stdout"].splitlines()[-1].startswith("linear: conflict")
    with kb.connect_closing() as conn:
        assert (lo.card_state(conn, held), lo.card_state(conn, healthy)) == (lo.CONFLICT, lo.CONFIRMED)
    sends, store = len(fake.sends), set(fake.store)
    step = cli("create", "Child card", "--assignee", "lane-a", "--parent", held, "--parent", healthy)
    assert step["exit"] == 0, step
    child = re.findall(r"t_[0-9a-f]{8}", step["stdout"])[0]
    assert child not in (held, healthy)
    assert step["stdout"].splitlines()[-1].startswith("linear: conflict"), step
    assert not [r for r in fake.sends[sends:] if child in r.key.split(">")]  # no card, no link of the child
    assert set(fake.store) == store                                       # no issue was created in Linear
    with kb.connect_closing() as conn:
        assert lo.card_state(conn, child) == lo.PENDING
        assert lo.conflict_hold(conn, child) == lo.REFUSE_PARENT_CONFLICT
    # ba6cd59ea457: the held link waits alone; the healthy parent's own later revisions still reach Linear
    step = cli("edit", healthy, "--title", "healthy two")
    assert step["exit"] == 0, step
    assert _remote_card(fake, healthy)["state"]["title"] == "healthy two"
    want = f"linear: pending ({healthy}: link_held ({child}: {lo.REFUSE_PARENT_CONFLICT}))"
    assert step["stdout"].splitlines()[-1] == want, step
    assert set(fake.store) == store                                       # still no issue for the child
