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


def pilot(tmp_path, monkeypatch, cross=None, deleted=False):
    """Legacy enrollment, then opt-in: the witness is pending and ordinary publication cannot certify it.

    ``cross``: also link the terminal card with an included one, ``"from_excluded"`` (x>b) or ``"into_excluded"``
    (b>x); ``deleted`` removes that link (a confirmed typed tombstone) before the card is archived.
    """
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
        edge = {"from_excluded": (x, b), "into_excluded": (b, x)}.get(cross)
        if edge:
            kb.link_tasks(conn, *edge, kind="derived-from")
    assert cli("linear-sync")["exit"] == 0
    if edge and deleted:
        with contextlib.closing(kb.connect()) as conn:
            assert kb.unlink_tasks(conn, *edge)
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


def _cross_deleted(fake, task, other):
    # A confirmed typed tombstone on an included record whose other endpoint is the excluded card.
    key = f"{other}>{task}"
    _meta(fake, task)["links"][key] = {"key": key, "kind": "link", "deleted": True, "removed_kind": "derived-from"}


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
    "cross_link": (lambda f, a, b, x: _cross(f, b, x), "crosses the excluded identity set"),
    "cross_into_excluded": (lambda f, a, b, x: _cross(f, x, b), "missing endpoint"),
    "cross_deleted_from_excluded": (lambda f, a, b, x: _cross_deleted(f, b, x), "crosses the excluded identity set"),
    "cross_deleted_into_excluded": (lambda f, a, b, x: _cross_deleted(f, x, b), "missing endpoint in excluded set"),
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


def test_receipts_survive_interrupted_clean_publication(tmp_path, monkeypatch):
    pilot(tmp_path, monkeypatch)
    original = cp._changed
    def interrupt(path, obj, state, **fields):
        if state == 'clean':
            raise OSError('interrupted publication')
        return original(path, obj, state, **fields)
    with monkeypatch.context() as ctx:
        ctx.setattr(cp, '_changed', interrupt)
        step = cli('linear-sync', '--checkpoint-bootstrap')
        assert step['exit'] == 3 and 'interrupted publication' in step['stdout']
    assert _proofs() > 0 and cp.read(_witness())['state'] == 'pending'
    assert cli('linear-sync', '--checkpoint-bootstrap')['exit'] == 0
    cold(tmp_path, monkeypatch)
    matched()


def test_bootstrap_transport_refusal(tmp_path, monkeypatch):
    pilot(tmp_path, monkeypatch)
    def refuse(self):
        raise lt.TransportRefused('team_pin:issue_outside_team')
    monkeypatch.setattr(lt.LinearTransport, 'recovery_issues', refuse)
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert step['exit'] == 3 and 'bootstrap refused' in step['stdout']
    assert _proofs() == 0 and cp.read(_witness())['state'] == 'pending'


@pytest.mark.parametrize('legacy', ['index', 'stamp'])
def test_pre_stamp_enrollment_requires_independent_exact_comparison(tmp_path, monkeypatch, legacy):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    entry = next(iter(_meta(fake, a)['comments'].values()))
    if legacy == 'index':
        entry['h'] = lt.comment_hash('stale legacy digest')
    else:
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute(f'DROP TABLE {cp.LINK_STAMPS}')
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert step['exit'] == 0, step
    cold(tmp_path, monkeypatch)
    matched()
    if legacy == 'index':
        fake.comments[entry['id']]['body'] += ' '
    else:
        _meta(fake, b)['links'][f'{a}>{b}']['state']['kind'] = 'blocks'
    refused('inventory does not match checkpoint')


@pytest.mark.parametrize('reverse', [False, True])
def test_unsent_crossing_is_certified_as_withheld(tmp_path, monkeypatch, reverse):
    fake, _, b, x, _ = pilot(tmp_path, monkeypatch)
    parent, child = (b, x) if reverse else (x, b)
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, parent, child, kind='derived-from')
        assert conn.execute('SELECT 1 FROM task_links WHERE parent_id=? AND child_id=?', (parent, child)).fetchone()
    before = len(fake.requests)
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert step['exit'] == 0 and 'excluded=1 withheld=1 ' in step['stdout'], step
    assert _mutations(fake, before) == [] and cp.read(_witness())['withheld']['kinds'] == {'derived-from': 1}
    cold(tmp_path, monkeypatch)
    assert 'excluded=1 withheld=1 ' in matched()['stdout']


def test_bootstrap_never_flushes_pending_writes(tmp_path, monkeypatch):
    fake, a, *_ = pilot(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, a, 'synthetic', 'synthetic pending comment')
    before, n = _execution_dump(), len(fake.requests)
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert _mutations(fake, n) == []
    assert step['exit'] == 3 and _execution_dump() == before
    assert 'run an ordinary linear-sync first' in step['stdout'], step
    assert cp.read(_witness())['state'] == 'pending'
    # The documented order: an ordinary sync sends the write, then the explicit bootstrap certifies.
    assert cli('linear-sync')['exit'] == 0
    step = cli('linear-sync', '--checkpoint-bootstrap')
    assert step['exit'] == 0 and 'checkpoint: bootstrapped' in step['stdout'], step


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


@pytest.mark.parametrize("cross", ["from_excluded", "into_excluded"])
def test_crossing_tombstone_refused_by_remote_recovery_and_local_projection(tmp_path, monkeypatch, cross):
    # Prism cb5a9855ca1d: exactly one excluded endpoint refuses before active or deleted handling, both directions.
    # A confirmed tombstone is the reachable case: an ACTIVE edge onto an archived card never settles (local changes
    # remain), and its remote form is covered by the cross_link / cross_into_excluded cases above.
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch, cross=cross, deleted=True)
    parent, child = (x, b) if cross == "from_excluded" else (b, x)
    key = f"{parent}>{child}"
    pending, before = _witness().read_bytes(), _execution_dump()
    n = len(fake.requests)
    # Remote recovery: the provider record of the edge is read first and refused.
    assert key in _meta(fake, child)["links"]
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 3 and "bootstrap refused" in step["stdout"], step
    assert ("crosses the excluded identity set" in step["stdout"] or "missing endpoint" in step["stdout"]), step
    # Local projection: with the provider record gone, the local mapped edge alone still refuses.
    _meta(fake, child)["links"].pop(key)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 3 and f"link {key}: crosses the excluded identity set" in step["stdout"], step
    assert _witness().read_bytes() == pending and _proofs() == 0 and _execution_dump() == before
    assert _mutations(fake, n) == []
    refused("checkpoint is pending")


def _as_version_1():
    # A clean witness written by #1144 (deployed 8c6284df): same digest bytes, version 1. Digest equality alone must
    # never promote it.
    obj = cp.read(_witness())
    assert obj["state"] == "clean" and obj["version"] == cp.FORMAT
    cp._store(_witness(), {**obj, "version": 1})
    return _witness().read_bytes()


def test_old_format_clean_witness_needs_explicit_recertification(tmp_path, monkeypatch):
    # Prism 094d17871468: neither the bootstrap shortcut nor the ordinary idle shortcut confirms a version 1 witness.
    fake, a, b, x, ca = pilot(tmp_path, monkeypatch)
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0
    old = _as_version_1()
    with monkeypatch.context() as ctx:   # unchanged revision, cold: refused, not "inventory does not match"
        (tmp_path / "v1").mkdir()
        cold(tmp_path / "v1", ctx)
        refused("predates record rows")
    n = len(fake.http)
    for _ in range(2):   # ordinary sync never confirms or republishes it, on this tick or the next
        step = cli("linear-sync")
        assert "checkpoint: confirmed" not in step["stdout"] and "predates record rows" in step["stdout"], step
        assert cp.read(_witness())["state"] == "pending" and cp.read(_witness())["version"] == 1
    assert "RecoveryIssues" not in fake.http[n:]
    refused("checkpoint is pending")
    # Explicit recertification reads the provider and publishes version 2; then the cold rebuild matches.
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 0 and "checkpoint: bootstrapped" in step["stdout"] and "excluded=1" in step["stdout"], step
    assert cp.read(_witness())["version"] == cp.FORMAT and cp.read(_witness())["state"] == "clean"
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        matched()
    assert old != _witness().read_bytes()


def test_old_format_clean_witness_with_altered_provider_refuses(tmp_path, monkeypatch):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch)
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0
    old = _as_version_1()
    _status(fake, b)
    n, before = len(fake.requests), _execution_dump()
    step = cli("linear-sync", "--checkpoint-bootstrap")   # on the clean version 1 witness: no shortcut
    assert step["exit"] == 3 and "does not match local source" in step["stdout"], step
    assert "already clean" not in step["stdout"]
    assert _witness().read_bytes() == old and _execution_dump() == before and _mutations(fake, n) == []
