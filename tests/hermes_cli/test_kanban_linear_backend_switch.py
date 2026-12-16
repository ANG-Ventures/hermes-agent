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
        if (self.read_faults.pop(0) if self.read_faults else "ok") == "fail":
            raise OSError("synthetic read outage")
        return self.store.get(remote_id)


def _home(tmp_path: Path, monkeypatch, name: str, *, linear: bool, enrol: bool = True, cfg: dict | None = None):
    root = tmp_path / name
    home = root / ".hermes"
    home.mkdir(parents=True)
    section = {"backend": {"boards": {"default": "linear"}}, "linear": {"boards": {"default": cfg or LINEAR_CFG}}}
    if linear:
        (home / "config.yaml").write_text(yaml.safe_dump({"kanban": section}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: root)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    if linear and enrol:
        with kb.connect_closing() as conn:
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


def cli(*argv: str) -> dict:
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(["--board", "default", *argv]))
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

def _assert_held(tid: str, step: dict, expect: str, reason: str) -> None:
    assert step["exit"] == 0, step
    assert step["stdout"].rstrip("\n").splitlines()[-1] == expect, step
    claim = cli("claim", tid)
    assert claim["exit"] == 1, claim
    assert _claim_rejections(tid)[-1] == reason


def test_lost_reply_leaves_the_card_pending(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "lost", linear=True)
    fake.faults, fake.read_faults = ["lost_reply"], ["ok", "fail"]   # written, reply lost, readback outage
    step = cli("create", "lost reply", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(tid, step, f"linear: pending ({tid}: read_failed)", lo.REFUSE_PENDING)


def test_timeout_is_bounded_and_leaves_the_card_pending(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "timeout", linear=True)
    monkeypatch.setattr(lo, "FLUSH_BUDGET_SECONDS", 0.5)
    fake.faults = ["hang"]
    step = cli("create", "timeout", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(tid, step, "linear: pending (timeout)", lo.REFUSE_PENDING)
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).title == "timeout"             # the local change stands
    fake.release.set()


def test_person_edit_before_send_is_held(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "person", linear=True)
    tid = _created(cli("create", "agent title", "--assignee", "lane-a"))
    (rid, remote), = fake.store.items()
    remote["state"]["title"] = "a person's title"                     # edited in Linear by a person
    step = cli("edit", tid, "--title", "agent title two")
    _assert_held(tid, step, f"linear: conflict ({tid}: person_edit)", lo.REFUSE_CONFLICT)
    assert fake.store[rid]["state"]["title"] == "a person's title"   # nothing sent over it
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).title == "agent title two"


def test_mismatch_after_send_is_held(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "mismatch", linear=True)
    fake.faults = ["rewrite"]
    step = cli("create", "agent text", "--assignee", "lane-a")
    tid = _created(step)
    _assert_held(tid, step, f"linear: conflict ({tid}: readback_mismatch)", lo.REFUSE_CONFLICT)


def test_json_output_keeps_its_shape(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "json", linear=True)
    fake.read_faults = ["fail"]
    step = cli("create", "json", "--assignee", "lane-a", "--json")
    payload = json.loads(step["stdout"])                              # stdout is still one JSON document
    assert step["stderr"].splitlines()[-1] == f"linear: pending ({payload['id']}: read_failed)"


def test_parent_pending_blocks_the_child_claim(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "parent", linear=True)
    parent = _created(cli("create", "parent", "--assignee", "lane-a"))
    child = _created(cli("create", "child", "--assignee", "lane-a"))
    assert cli("link", parent, child)["exit"] == 0                   # flushed: both cards confirmed
    with kb.connect_closing() as conn:                                # a parent change nobody flushed
        kb.edit_task(conn, parent, title="edited behind the verbs")
        assert lo.card_state(conn, child) == lo.CONFIRMED
    assert cli("claim", child)["exit"] == 1
    assert _claim_rejections(child)[-1] == lo.REFUSE_PARENT_PENDING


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
        gate = lo.linear_gate(conn, "default", build=lambda enrollment: transport)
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


# --- B2: the dispatcher's claim takes the gate ----------------------------------------------------------------------

def test_dispatcher_does_not_claim_a_pending_card(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    _home(tmp_path, monkeypatch, "dispatch", linear=True)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="pending", assignee="lane-a")   # created behind the verbs: never flushed
        spawned = []
        kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or None,
                         board="default")
        assert spawned == [] and kb.get_task(conn, tid).status == "ready"
    assert lo.REFUSE_PENDING in _claim_rejections(tid)


# --- B3 on the worker tools ------------------------------------------------------------------------------------------

def test_worker_tool_appends_the_line(tmp_path, monkeypatch, fake, all_assignees_spawnable):
    from tools import kanban_tools as kt

    _home(tmp_path, monkeypatch, "tool", linear=True)
    tid = _created(cli("create", "tool card", "--assignee", "lane-a"))
    fake.read_faults = ["fail"]

    def handler(args, **kw):
        with kb.connect_closing() as conn:
            kb.add_comment(conn, args["task_id"], "lane-a", "tool note")
        return json.dumps({"ok": True})

    out = kt._with_linear(handler)({"task_id": tid, "board": "default"})
    first, line = out.split("\n")
    assert json.loads(first) == {"ok": True} and line.startswith("linear: pending (")
