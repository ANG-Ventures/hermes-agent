"""Existing-enrollment bootstrap of the opt-in recovery checkpoint (t_9f176ac4), pilot-shaped and synthetic only.

The board was enrolled and confirmed BEFORE the checkpoint was activated: no exact outbound receipts, comment indexes
in the legacy normalized {id, h} form, W7 rewritten descriptions, and a mapped card that became terminal and excluded
(its record predates `src`). Real `linear-sync`, `linear-sync --checkpoint-bootstrap` and `--rebuild` run against
the recorded GraphQL fake; nothing touches a live board or the network.
"""
import contextlib
import json
import sqlite3
import uuid
from copy import deepcopy

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_linear_recovery as recovery, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched, refused
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli
from tests.hermes_cli.test_kanban_linear_w7 import BODY, REAL, RewritingLinear, linear_markdown

# Interior trailing blanks: the normalized legacy h folds them, the exact bytes keep them (the local store itself
# strips only the final trailing whitespace at write time).
LEGACY_COMMENT = "alpha comment  \nsecond line"
assert lo.normalize(LEGACY_COMMENT) != LEGACY_COMMENT


class PilotLinear(RecoveryLinear, RewritingLinear):
    pass


def _meta(fake, task):
    return next(x["metadata"] for issue in fake.issues.values() for x in issue["attachments"].values()
                if x["metadata"]["task_id"] == task)


def _iid(fake, task):
    return next(i for i, issue in fake.issues.items() for x in issue["attachments"].values()
                if x["metadata"]["task_id"] == task)


def _witness():
    return cp._path(kb.kanban_db_path().resolve())


def _execution_dump():
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:
        names = [n for (n,) in raw.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
                 if not n.startswith(cp.PROOF)]
        return {n: sorted(map(repr, raw.execute(f"SELECT * FROM {n}"))) for n in names}


def _proofs():
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:
        return raw.execute(f"SELECT count(*) FROM {cp.PROOF}").fetchone()[0]


def _mutations(fake, start):
    return [op for op in fake.ops()[start:] if op.endswith(("Create", "Update", "Delete", "Archive"))]


def pilot(tmp_path, monkeypatch):
    """Legacy enrollment, then opt-in: the witness is pending and ordinary publication cannot certify it."""
    fake = PilotLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + f"        real_text: {REAL}\n        send: deferred\n")
        a = kb.create_task(conn, title="alpha card", body=BODY, priority=7)
        b = kb.create_task(conn, title="bravo card", body="bravo note")
        x = kb.create_task(conn, title="terminal card", body="terminal note")
        kb.link_tasks(conn, a, b, kind="derived-from")
        ca = kb.add_comment(conn, a, "synthetic", LEGACY_COMMENT)
        kb.add_comment(conn, x, "synthetic", "terminal comment")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.archive_task(conn, x)
    assert cli("linear-sync")["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert lo.excluded_cards(conn) == {x}
    # Pre-activation records as the pilot holds them: every comment index entry legacy, the excluded card pre-src.
    for issue in fake.issues.values():
        for att in issue["attachments"].values():
            meta = att["metadata"]
            for key, entry in list(meta["comments"].items()):
                meta["comments"][key] = {"id": entry["id"], "h": lt.comment_hash(fake.comments[entry["id"]]["body"])}
    _meta(fake, x)["card"].pop("src")
    assert _meta(fake, a)["card"]["src"] == BODY and fake.issues[_iid(fake, a)]["description"] == linear_markdown(BODY)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n")
    step = cli("linear-sync")
    assert "checkpoint: unavailable" in step["stdout"], step
    assert cp.read(_witness())["state"] == "pending"
    return fake, a, b, x, ca


def test_pilot_shape_fails_ordinary_cold_recovery(tmp_path, monkeypatch):
    # The observed failure: without a checkpoint the W7 descriptions read as "differs"; with the pending witness the
    # rebuild refuses, and the ordinary publisher cannot certify legacy or excluded records.
    fake, a, _, x, _ = pilot(tmp_path, monkeypatch)
    refused("checkpoint is pending")
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx, copy=False)
        result = cli("linear-sync", "--rebuild")
        assert result["exit"] == 3 and "source text missing or differs" in result["stderr"], result


def test_bootstrap_then_witness_only_rebuild_and_show(tmp_path, monkeypatch):
    fake, a, b, x, ca = pilot(tmp_path, monkeypatch)
    before, pending = _execution_dump(), _witness().read_bytes()
    n = len(fake.requests)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 0, step
    assert "checkpoint: bootstrapped" in step["stdout"] and "excluded=1" in step["stdout"], step
    assert _mutations(fake, n) == [] and _execution_dump() == before   # receipts only, in the checkpoint tables
    witness = cp.read(_witness())
    assert witness["state"] == "clean" and witness["excluded"] == [[x, _iid(fake, x)]]
    assert _witness().read_bytes() != pending and _witness().stat().st_size < 4096
    # Idle afterwards: the ordinary publisher accepts the bootstrapped receipts without another provider scan.
    n = len(fake.http)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    assert "RecoveryIssues" not in fake.http[n:]
    # Config + witness only: no surviving board DB or map.
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        result = matched()
        assert "excluded=1" in result["stdout"] and "staged=2" in result["stdout"], result
        assert not kb.kanban_db_path().exists()
        got = json.loads(cli("show", a, "--json")["stdout"])
        assert got["task"] == {"id": a, "title": "alpha card", "body": BODY, "status": "blocked", "assignee": None}
        assert [(c["id"], c["body"]) for c in got["comments"]] == [(ca, LEGACY_COMMENT)]   # exact legacy bytes
        assert cli("show", x, "--json")["exit"] != 0   # excluded: identity counted, content never staged
        assert json.loads(cli("list", "--json")["stdout"]) == []   # execution queue, not staged records


def _drop(fake, task):
    fake.issues.pop(_iid(fake, task))


def _duplicate(fake, task):
    copy = deepcopy(fake.issues[_iid(fake, task)])
    copy["id"] = str(uuid.uuid4())
    fake.issues[copy["id"]] = copy


def _extra(fake, task):
    copy = deepcopy(fake.issues[_iid(fake, task)])
    copy["id"] = str(uuid.uuid4())
    for url, att in list(copy["attachments"].items()):
        ghost = "t_0badc0de"
        att["metadata"]["task_id"] = att["metadata"]["card"]["id"] = ghost
        att["metadata"]["comments"], att["metadata"]["links"] = {}, {}
        att["url"] = url.rsplit("/", 1)[0] + "/" + ghost
        copy["attachments"] = {att["url"]: att}
    fake.issues[copy["id"]] = copy


def _comment(fake, task):
    entry = next(iter(_meta(fake, task)["comments"].values()))
    fake.comments[entry["id"]]["body"] = "coherently altered comment"
    entry["h"] = lt.comment_hash("coherently altered comment")


def _normalized_only(fake, task):
    # The legacy h still matches (it is over the normalized form); only the exact bytes differ.
    entry = next(iter(_meta(fake, task)["comments"].values()))
    body = fake.comments[entry["id"]]["body"]
    fake.comments[entry["id"]]["body"] = lo.normalize(body)
    assert lo.normalize(body) != body and entry == {"id": entry["id"], "h": lt.comment_hash(lo.normalize(body))}


def _status(fake, task):
    _meta(fake, task)["card"]["status"] = "done"


def _priority(fake, task):
    _meta(fake, task)["card"]["priority"] = 8


def _cross(fake, task, other):
    meta = _meta(fake, task)
    key = f"{other}>{task}"
    meta["links"][key] = {"key": key, "kind": "link",
                          "state": {"parent_id": other, "child_id": task, "kind": "derived-from"}}


def _description(fake, task):
    fake.issues[_iid(fake, task)]["description"] += "\nperson change"


CASES = {
    "omitted": (lambda f, a, b, x: _drop(f, b), "does not match local source"),
    "omitted_excluded": (lambda f, a, b, x: _drop(f, x), "excluded record missing"),
    "duplicate": (lambda f, a, b, x: _duplicate(f, a), "duplicate"),
    "extra": (lambda f, a, b, x: _extra(f, a), "does not match local source"),
    "changed_comment": (lambda f, a, b, x: _comment(f, a), "does not match local source"),
    "legacy_h_matches_bytes_differ": (lambda f, a, b, x: _normalized_only(f, a), "does not match local source"),
    "changed_description": (lambda f, a, b, x: _description(f, a), "does not match local source"),
    "changed_status": (lambda f, a, b, x: _status(f, b), "does not match local source"),
    "changed_priority": (lambda f, a, b, x: _priority(f, a), "does not match local source"),
    "cross_link": (lambda f, a, b, x: _cross(f, b, x), "missing endpoint"),
    "cross_into_excluded": (lambda f, a, b, x: _cross(f, x, b), "missing endpoint"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_bootstrap_refusals_keep_witness_pending_and_receipts_absent(tmp_path, monkeypatch, case):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    mutate, reason = CASES[case]
    good = deepcopy(fake.issues), deepcopy(fake.comments)
    mutate(fake, a, b, x)
    pending, before = _witness().read_bytes(), _execution_dump()
    n = len(fake.requests)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 3 and "checkpoint: bootstrap refused" in step["stdout"] and reason in step["stdout"], step
    assert _witness().read_bytes() == pending and _proofs() == 0 and _execution_dump() == before
    assert _mutations(fake, n) == []
    refused("checkpoint is pending")
    fake.issues, fake.comments = good
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0
    assert cp.read(_witness())["state"] == "clean"


@pytest.mark.parametrize("case", sorted(CASES))
def test_cold_rebuild_refusals_preserve_previous_stage(tmp_path, monkeypatch, case):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0
    cold(tmp_path, monkeypatch)
    matched()
    stage = recovery.location("default")[0]
    saved = stage.read_bytes()
    mutate, _ = CASES[case]
    mutate(fake, a, b, x)
    result = cli("linear-sync", "--rebuild")
    assert result["exit"] == 3, result
    assert stage.read_bytes() == saved and not kb.kanban_db_path().exists()


def test_bootstrap_never_flushes_pending_writes(tmp_path, monkeypatch):
    fake, a, *_ = pilot(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, a, 'synthetic', 'synthetic pending comment')
    before, n = _execution_dump(), len(fake.requests)
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert _mutations(fake, n) == []
    assert step['exit'] == 3 and _execution_dump() == before
    assert cp.read(_witness())['state'] == 'pending'


def test_bootstrap_scope_refusals(tmp_path, monkeypatch):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    assert cli("linear-sync", "--checkpoint-bootstrap", "--dry-run")["exit"] == 2
    assert cli("linear-sync", "--checkpoint-bootstrap", "--rebuild")["exit"] == 2
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("        recovery_checkpoint: true\n", ""))
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] != 0 and "checkpoint" in (step["stdout"] + step["stderr"]), step
    assert cp.read(_witness())["state"] == "pending"


def test_new_exclusion_after_bootstrap_stays_pending_until_bootstrapped_again(tmp_path, monkeypatch):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, a, b)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]   # the carried exclusion still matches
    assert cp.read(_witness())["excluded"] == [[x, _iid(fake, x)]]
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        matched()


def test_witness_rejects_malformed_or_oversized_exclusions(tmp_path):
    path = tmp_path / "w"
    base = {"version": 1, "scope": ["default", "w", "t", "n"], "incarnation": uuid.uuid4().hex, "file": [1, 1],
            "generation": 1, "state": "pending", "digest": None, "serial": uuid.uuid4().hex}
    iid = str(uuid.uuid4())
    for bad in ([], [["t_0000000a", iid]] * 2, [["t_0000000b", iid], ["t_0000000a", iid]], [["x", iid]],
                [["t_0000000a", "not-a-uuid"]],
                [[f"t_{i:08x}", str(uuid.UUID(int=i))] for i in range(cp.EXCLUDED_MAX + 1)]):
        path.write_bytes(json.dumps({**base, "excluded": bad}).encode())
        with pytest.raises(cp.CheckpointError):
            cp.read(path)
    path.write_bytes(json.dumps({**base, "excluded": [["t_0000000a", iid]]}).encode())
    assert cp.read(path)["excluded"] == [["t_0000000a", iid]]
