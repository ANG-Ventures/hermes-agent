"""D2 Z1: the wait and requirement rows are the only record; card text places, holds and releases nothing."""
import argparse
import ast
import json
import re
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_waits as waits, kanban_headroom, kanban_host_capabilities as khc
from hermes_cli import kanban_continuation as cont, kanban_db_attrs as attrs, kanban_db_dispatch as dispatch
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli import kanban_overlap as overlap, kanban_pr_gate as gate, record_switch
from hermes_cli.kanban_db_dispatch import check_respawn_guard as guard
from tests.hermes_cli import kanban_records_board as rec

SSH = "Restart it: ssh nas-truenas 'sudo -n systemctl restart smbd'"
# Every module that still matches a replaced line, and why. Remove the row with its last caller.
READERS = {
    "kanban_create_placement.py": "quotes the host: line in the create preview",
    "kanban_db.py": "block: is an unblock_when stated at all",
    "kanban_host_capabilities.py": "requires: for kanban_db_attrs, which writes the rows",
    "kanban_db_waits.py": "unblock_when: this module writes the rows",
    "kanban_human_ask.py": "splits the ask from its unblock_when line to show it",
    "kanban_lifecycle_guards.py": "the event gate of a scheduled card that a raw writer made",
    "kanban_placement_block.py": "reads a block reason, and writes the re-route line",
    "kanban_pr_intent.py": "skips the directive lines when it reads the intent",
    "kanban_studio_pin.py": "refuses a bare host: studio at create",
    "kanban_worker_pool.py": "host: and reach: for kanban_db_attrs; portable(body=...) for hermes-home",
}


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    # The switches are gone: a config that still says off changes nothing.
    rec.switch(home, waits="off", attrs="off", placement="off")
    (home / "fleet").mkdir()
    (home / "fleet" / "host-capabilities.json").write_text(json.dumps({
        "schema": 1, "hosts": {}, "capabilities": {
            "nas-admin": {"probe": "true", "ssh_root": ["nas-truenas"]}, "docker": {"probe": "true"}}}), encoding="utf-8")
    assert khc.load_map(home / "fleet").ssh_root == {"nas-truenas": "nas-admin"}
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


def _patterns(path):
    """Every constant pattern the module hands to ``re``, compiled with the flags of its call."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "re"
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            words = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
            yield re.compile(node.args[0].value, (re.I if words & {"I", "IGNORECASE"} else 0)
                             | (re.M if words & {"M", "MULTILINE"} else 0))


def test_a_new_reader_of_a_replaced_line_is_named():  # noqa: source-proxy -- the property is about the source
    lines = ("requires: docker", "host: ci-box", "host: studio", "reach: ci-box", "footprint: ram_gb=8",
             "unblock_when: pr_merged:o/r#1", "unblock_when: event:x")
    found = {path.name for path in Path(kb.__file__).parent.glob("kanban*.py") for pattern in _patterns(path)
             for line in lines
             if pattern.search(line) and not pattern.search(re.sub(r"^[a-z]+", "zqx", line))}
    assert found == set(READERS)


@pytest.mark.parametrize("name", ["waits", "attrs", "placement"])
def test_the_switch_is_gone(board, name):
    assert record_switch.mode(name) == "on"


@pytest.mark.parametrize("fields", [
    {}, {"requires": ["docker"]},
])
def test_ssh_sudo_without_its_row_is_refused(board, fields):
    with pytest.raises(ValueError, match="--requires nas-admin"):
        kb.create_task(board, title="t", body=SSH, typed_attrs=kb.card_flags(fields))
    assert not board.execute("SELECT 1 FROM tasks").fetchone()
    tid = kb.create_task(board, title="t", body="work")
    with pytest.raises(ValueError, match="--requires nas-admin"):
        kb.edit_task(board, tid, body=SSH)
    assert SSH not in kb.get_task(board, tid).body
    assert kb.ssh_root_problem(board, tid, SSH) and not kb.ssh_root_problem(board, tid)
    triage = kb.create_task(board, title="t", triage=True)
    with pytest.raises(ValueError, match="--requires nas-admin"):
        kb.specify_triage_task(board, triage, body=SSH)
    assert kb.get_task(board, triage).status == "triage"


@pytest.mark.parametrize("body,fields", [
    (SSH, {"requires": ["nas-admin"]}),
    (SSH, {"requires": ["none"]}),
    ("requires: nas-admin (root on the NAS)\n" + SSH, {}),
    ("ssh nas-truenas uptime && sudo reboot", {}),
])
def test_ssh_sudo_with_its_row_is_stored(board, body, fields):
    tid = kb.create_task(board, title="t", body=body, typed_attrs=kb.card_flags(fields))
    assert not kb.ssh_root_problem(board, tid, body + "\nmore") and kb.edit_task(board, tid, body=body + "\nmore")


@pytest.mark.parametrize("verb,reply", [
    ("specify", {"title": "t", "body": SSH}), ("decompose", {"fanout": False, "title": "t", "body": SSH})])
def test_a_refused_text_does_not_end_the_sweep(board, monkeypatch, capsys, verb, reply):
    from hermes_cli import kanban, kanban_decompose, kanban_specify

    bad, good = (kb.create_task(board, title=name, triage=True, assignee="alpha") for name in ("bad", "good"))
    for mod in (kanban_specify, kanban_decompose):
        monkeypatch.setattr(mod, "_call_aux", lambda verb, tid, **_: (
            json.dumps(reply if tid == bad else {**reply, "body": "work"}), ""))
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    args = parser.parse_args(["kanban", verb, "--all", "--json"])
    assert getattr(kanban, f"_cmd_{verb}")(args) == 0
    said = {row["task_id"]: row for row in map(json.loads, capsys.readouterr().out.splitlines())}
    assert not said[bad]["ok"] and "--requires nas-admin" in said[bad]["reason"] and said[good]["ok"]
    assert kb.get_task(board, bad).status == "triage" and kb.get_task(board, good).body == "work"


def _verdict(board, tid, mode, pin):
    """What dispatch decides for the card: only ci-box has the access, ``pin`` is the host the card names."""
    cmap = khc.CapabilityMap(capabilities=("nas-admin",), hosts={"ci-box": frozenset({"nas-admin"}), "ace-ai": frozenset()},
                             ssh_root={"nas-truenas": "nas-admin"}, soft={"nas-admin": False})
    caps = khc.CapabilityTick(cmap=cmap, mode=mode, enforce=(), pool_hosts=("ci-box", "ace-ai"))
    hosts = [kwp.PoolHost(name=name, ssh_host=name, ssh_user=kwp.SSH_USER, slots=2, capacity_pct=0.8, absence="required",
                          profiles=("alpha",), state="active", enabled=True, priority=0) for name in caps.pool_hosts]
    cfg = kwp.PoolConfig(hosts=caps.pool_hosts, profiles=("alpha",), pool_hosts=tuple(hosts), ssh_skills=frozenset(),
                         reach_aliases=("nas-truenas",))
    plan = kwp.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg)
    row = dict(board.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    view, out = dispatch._PlacementRow(row, attrs.requirements(board, tid)), {}
    route = dispatch._route_row(board, view, plan, None, {}, {}, caps=caps, caps_out=out, studio_on=False)
    return route, out.get("only", {}).get(tid), cont.origin_hard_refusal(board, row, cfg, pin, caps)


@pytest.mark.parametrize("mode", [khc.WARN, khc.ENFORCE])
@pytest.mark.parametrize("requires,host,route,only,origin", [
    ("none", "ace-ai", ("pin", "ace-ai"), None, None),           # quoted: it runs anywhere
    ("none", None, ("portable", None), None, None),
    ("nas-admin", None, ("portable", None), ("ci-box",), "needs nas-admin"),
    ("nas-admin", "ci-box", ("pin", "ci-box"), None, None),
    ("nas-admin", "ace-ai", ("wait", "not_portable:requires:nas-admin"), None, "needs nas-admin"),
])
def test_the_ssh_row_places_the_card(board, mode, requires, host, route, only, origin):
    tid = kb.create_task(board, title="t", body="work", assignee="alpha")
    for name, value in (("requires", requires), ("host", host)):
        if value:
            attrs.set_attr(board, tid, name, value, source="flag")
    assert kb.edit_task(board, tid, body=SSH)
    got, hosts, refusal = _verdict(board, tid, mode, host or "ace-ai")
    assert (got, hosts) == (route, only)
    assert (origin in refusal) if origin else refusal is None


def test_a_pull_request_in_the_reason_releases_nobody(board):
    asked = []
    tid = kb.create_task(board, title="t")
    kb.claim_task(board, tid)
    assert kb.block_task(board, tid, kind="needs_input", reason="merge o/r#7 then unblock me",
                         expected_run_id=kb.get_task(board, tid).current_run_id)
    assert gate.reevaluate_pr_gates(board, query_fn=lambda *a: asked.append(a)) == []
    assert not asked and kb.get_task(board, tid).status == "blocked"


def test_an_overlap_event_without_a_row_holds_nobody(board):
    tid = kb.create_task(board, title="t")
    board.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,?,?,?)",
                  (tid, overlap.OVERLAP_EVENT, json.dumps({"hold_until": int(time.time()) + 600}), int(time.time())))
    assert guard(board, tid) is None and not waits.open_waits(board, tid)


def test_a_footprint_line_is_text(board):
    tid = kb.create_task(board, title="t", body="footprint: ram_gb=8 threads=4")
    row = board.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    assert kanban_headroom.job_for_row(board, row).footprint is None


def test_an_overlap_wait_opened_by_hand_holds_until_it_is_closed(board):
    tid = kb.create_task(board, title="t", assignee="alpha")
    kb.card_records("waits", ["open", tid, "overlap:t_123"], conn=board)
    assert guard(board, tid) == "overlap_hold"
    waits.close_waits(board, tid, scope="spawn", kind="overlap", state="released")
    assert guard(board, tid) is None


def test_a_requirement_taken_out_by_hand_does_not_excuse_an_edit(board):
    tid = kb.create_task(board, title="t", body="requires: none\nwork", assignee="alpha")
    assert attrs.remove_attr(board, tid, "requires", "none")
    assert "nas-admin" in kb.ssh_root_problem(board, tid, "requires: none\n" + SSH)


@pytest.mark.parametrize("held", [True, False])
def test_a_reviewer_claims_his_card_and_a_kept_worker_does_not(board, monkeypatch, held):
    """ruling t_79ee9922-review-claim: the hold takes the card; one handed back before it kept its worker."""
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: "_review-hold")
    tid = kb.create_task(board, title="t", assignee="alpha")
    kb.claim_task(board, tid)
    assert kb.request_review(board, tid, summary="s", reviewer="_review-hold", force=True)
    assert kb.get_task(board, tid).assignee == "_review-hold"
    board.execute("UPDATE tasks SET assignee=? WHERE id=?", ("alpha" if held else "reader", tid))
    assert bool(kb.claim_review_task(board, tid)) is not held


def test_a_linear_issue_with_a_quoted_command_becomes_a_held_card(board):
    from hermes_cli import kanban_linear_intake as intake

    enrolled = intake.Enrollment(enrollment_id="e", workspace_id="w", team_id="t")
    issue = "11111111-2222-4333-8444-555555555555"
    got = intake.intake_issue(board, enrolled, intake.IssueCreated(
        workspace_id="w", team_id="t", issue_id=issue, title="NAS", description=SSH))
    assert got.outcome == intake.CREATED and kb.get_task(board, got.task_id).status == "blocked"
