"""t_d94d416c: opt-in recovery of comment authors and timestamps on a Linear board.

Synthetic boards and the recorded GraphQL fake only; the real kanban parser drives every verb. Covers: default off and
the destination binding, identical bodies with distinct authors/times (hot + retained), legacy entries left unknown,
the explicit idempotent upgrade (lost reply, no duplicate creates, no issue-text write), checkpoint-bound provenance
(tamper, strip), private labels refused before send, and execution unchanged.
"""
from __future__ import annotations

import contextlib
import json
import time
from copy import deepcopy

import pytest

from hermes_cli import kanban_backend_setting as kbs, kanban_db as kb
from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_transport import NS, TEAM, _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli
from tools.registry import registry

REF = "12345678901234567"
ATTR = f'        comment_attribution: {{approved_ref: "{REF}", team_id: {TEAM}, namespace: {NS}}}\n'
BODY = "synthetic comment one"
T1, T2, T3 = 1_700_000_001, 1_700_000_002, 1_700_000_003


def _comment(conn, card, author, at, body=BODY):
    real = time.time
    time.time = lambda: float(at)
    try:
        return kb.add_comment(conn, card, author, body)
    finally:
        time.time = real


def _config(extra=""):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + extra)


def _board(tmp_path, monkeypatch, *, attribution=True, checkpoint=True):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        _config(("        recovery_checkpoint: true\n" if checkpoint else "") + (ATTR if attribution else ""))
        card = kb.create_task(conn, title="alpha card", body="synthetic note")
        other = kb.create_task(conn, title="bravo card")
        keys = [_comment(conn, card, "alpha-bot", T1), _comment(conn, card, "bravo/operator", T2),
                _comment(conn, other, "charlie", T3, "synthetic comment two")]
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    return fake, card, other, keys


def _index(fake, card):
    return next(a["metadata"] for issue in fake.issues.values() for a in issue["attachments"].values()
                if a["metadata"]["task_id"] == card)["comments"]


def _cold(tmp_path, monkeypatch, name="cold", *, witness=True):
    source, cfg = kb.kanban_db_path(), kb.kanban_home() / "config.yaml"
    home = tmp_path / name
    home.mkdir()
    (home / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(home))
    if witness and cp._path(source).exists():
        cp._path(kb.kanban_db_path()).write_bytes(cp._path(source).read_bytes())
    return home


def _show(card):
    shown = cli("show", card, "--json")
    assert shown["exit"] == 0, shown
    view = json.loads(shown["stdout"])
    assert json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": card})) == view
    return view


def _who(view):
    return [(c["id"], c.get("author"), c.get("created_at"), (c.get("attribution") or {}).get("provenance"))
            for c in view["comments"]]


# --- setting -------------------------------------------------------------------------------------------------------

def test_setting_default_off_bound_to_destination_and_independent_of_real_text():
    base = {"namespace": NS, "team_id": TEAM, "workspace_id": "org"}
    good = {"approved_ref": REF, "team_id": TEAM, "namespace": NS}
    assert not kbs.comment_attribution_approved(base)
    assert kbs.comment_attribution_approved({**base, "comment_attribution": good})
    for bad in ({**good, "team_id": "team-elsewhere"}, {**good, "namespace": "sandbox-other"},
                {**good, "approved_ref": "123"}, {"approved_ref": REF}, {**good, "extra": "x"}, True, REF):
        assert not kbs.comment_attribution_approved({**base, "comment_attribution": bad}), bad
    real = {**base, "real_text": {"approved_ref": REF}}
    assert "comment_attribution" not in kbs._linear_entry({"linear": {"boards": {"b": real}}}, "b")
    on = kbs._linear_entry({"linear": {"boards": {"b": {**base, "comment_attribution": good}}}}, "b")
    assert on["comment_attribution"] is True and "real_text" not in on


@pytest.mark.parametrize("author", ["ace@example.com", "15551234567", "two words", "alpha+tag", "x" * 65, ""])
def test_private_or_malformed_author_labels_are_refused(author):
    with pytest.raises(lt.TransportRefused, match="author"):
        lt.attribution(author, T1)
    for at in (0, -1, T1 * 1000, "1700000001", 1.5, True):
        with pytest.raises(lt.TransportRefused, match="created_at"):
            lt.attribution("alpha-bot", at)
    assert lt.attribution("apollo/operator", T1) == ("apollo/operator", T1)


# --- send and cold recovery ---------------------------------------------------------------------------------------

def test_identical_bodies_distinct_authors_recover_twice_matched_to_checkpoint(tmp_path, monkeypatch):
    fake, card, other, (a, b, c) = _board(tmp_path, monkeypatch)
    index = _index(fake, card)
    assert index[str(a)][lt.ATTRIBUTION_AUTHOR] == "alpha-bot" and index[str(a)][lt.ATTRIBUTION_TIME] == T1
    assert index[str(b)][lt.ATTRIBUTION_AUTHOR] == "bravo/operator" and index[str(b)][lt.ATTRIBUTION_TIME] == T2
    assert set(index[str(a)]) == {"id", lt.COMMENT_EXACT_V1, "a", "t"}   # no other field leaves
    assert {fake.comments[e["id"]]["body"] for e in index.values()} == {BODY}   # identical bodies
    # a retained (rotated) comment keeps its stored author/time through the checkpoint
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id=?", (b,))
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert tuple(conn.execute("SELECT author, created_at FROM kanban_capture_retained WHERE comment_id=?",
                                  (b,)).fetchone()) == ("bravo/operator", T2)
    origin = kb.kanban_db_path()
    _cold(tmp_path, monkeypatch)
    first = cli("linear-sync", "--rebuild")
    assert first["exit"] == 0 and "completeness=matched-to-checkpoint" in first["stdout"], first
    view = _show(card)
    assert _who(view) == [(a, "alpha-bot", T1, "matched-to-checkpoint"), (b, "bravo/operator", T2, "matched-to-checkpoint")]
    assert all("never authorization" in x["attribution"]["note"] for x in view["comments"])
    assert "author/time recorded for 2 (2 matched-to-checkpoint, 0 uncertified)" in view["recovery"]["comment_text"]
    text = cli("show", card)["stdout"]
    assert 'by "alpha-bot" at 1700000001, matched-to-checkpoint' in text
    assert _who(_show(other)) == [(c, "charlie", T3, "matched-to-checkpoint")]
    # recover twice: same bytes, same view; still non-operational and not executable
    second = cli("linear-sync", "--rebuild")
    assert second == first and _show(card) == view
    assert view["task"]["status"] == "blocked" and view["task"]["assignee"] is None
    assert cli("claim", card)["exit"] == 1
    assert json.loads(cli("list", "--json")["stdout"]) == []   # execution queue, not staged records
    assert origin.exists()


def test_without_checkpoint_attribution_is_uncertified_never_matched(tmp_path, monkeypatch):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, checkpoint=False)
    _cold(tmp_path, monkeypatch, witness=False)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0 and "completeness=unknown" in step["stdout"], step
    assert _who(_show(card)) == [(a, "alpha-bot", T1, "uncertified"), (b, "bravo/operator", T2, "uncertified")]
    # an unsafe value written into Linear is refused at recovery, never displayed
    _index(fake, card)[str(a)]["a"] = "ace@example.com"
    bad = cli("linear-sync", "--rebuild")
    assert bad["exit"] == 3 and "unsafe or malformed comment attribution" in bad["stderr"], bad
    # attribution on a legacy entry is refused, too
    index = _index(fake, card)
    index[str(a)] = {"id": index[str(a)]["id"], "h": lt.comment_hash(BODY), "a": "alpha-bot", "t": T1}
    assert "attribution on a legacy comment entry" in cli("linear-sync", "--rebuild")["stderr"]


@pytest.mark.parametrize("tamper", ["author", "time", "strip", "swap"])
def test_tampered_or_missing_attribution_never_certifies(tmp_path, monkeypatch, tamper):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch)
    _cold(tmp_path, monkeypatch)
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    from hermes_cli import kanban_linear_recovery as recovery
    cache = recovery.location("default")[0]
    saved, view = cache.read_bytes(), _show(card)
    index = _index(fake, card)
    if tamper == "author":
        index[str(a)]["a"] = "mallory"
    elif tamper == "time":
        index[str(a)]["t"] = T1 + 1
    elif tamper == "strip":
        del index[str(a)]["a"], index[str(a)]["t"]
    else:   # coherent swap of two identical-body comments' attribution
        index[str(a)]["a"], index[str(b)]["a"] = index[str(b)]["a"], index[str(a)]["a"]
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "does not match checkpoint" in step["stderr"], step
    assert cache.read_bytes() == saved and _show(card) == view


# --- egress --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("author", ["ace@example.com", "15551234567"])
def test_private_label_is_held_visibly_before_send(tmp_path, monkeypatch, author):
    fake, card, _, _ = _board(tmp_path, monkeypatch)
    before = len(fake.comments)
    with contextlib.closing(kb.connect()) as conn:
        key = _comment(conn, card, author, T3)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"comment {key}: egress:attribution_unapproved:author" in step["stdout"], step
    assert len(fake.comments) == before and str(key) not in _index(fake, card)
    dry = cli("linear-sync", "--dry-run")
    assert "egress:attribution_unapproved:author" in dry["stdout"], dry


def test_off_and_other_destination_send_unattributed_and_refuse_upgrade(tmp_path, monkeypatch):
    fake, card, _, (a, _, _) = _board(tmp_path, monkeypatch, attribution=False)
    assert _index(fake, card)[str(a)] == lt.comment_entry(_index(fake, card)[str(a)]["id"], BODY)
    _config(ATTR.replace(NS, "sandbox-other"))   # approval for another destination: still off
    with contextlib.closing(kb.connect()) as conn:
        key = _comment(conn, card, "ace@example.com", T3)   # not judged: attribution is off
    assert cli("linear-sync")["exit"] == 0
    assert set(_index(fake, card)[str(key)]) == {"id", lt.COMMENT_EXACT_V1}
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 3 and "requires an existing enrollment with comment_attribution" in step["stderr"]
    _cold(tmp_path, monkeypatch)
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    view = _show(card)
    assert all("attribution" not in c and "author" not in c for c in view["comments"])   # legacy unknown untouched
    assert view["recovery"]["comment_text"].endswith("author/time unavailable")


# --- explicit upgrade of existing comments ------------------------------------------------------------------------

def _enable(fake):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + ATTR)


def test_upgrade_is_explicit_idempotent_and_scoped(tmp_path, monkeypatch):
    fake, card, other, (a, b, c) = _board(tmp_path, monkeypatch, attribution=False)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id=?", (b,))   # retained before the upgrade
    assert cli("linear-sync")["exit"] == 0
    # a legacy normalized-hash entry stays legacy and unknown
    index = _index(fake, other)
    index[str(c)] = {"id": index[str(c)]["id"], "h": lt.comment_hash("synthetic comment two")}
    _enable(fake)
    issues, comments = deepcopy({i: (x["title"], x["description"]) for i, x in fake.issues.items()}), set(fake.comments)
    plain = cli("linear-sync")   # an ordinary sync never upgrades
    assert plain["exit"] == 0 and _index(fake, card)[str(a)] == lt.comment_entry(_index(fake, card)[str(a)]["id"], BODY)
    n = len(fake.http)
    up = cli("linear-sync", "--attribution-upgrade")
    assert up["exit"] == 3, up   # the legacy entry is refused, the others upgraded
    assert "upgraded=2 already=0 refused=1" in up["stdout"] and "attribution_legacy_untouched" in up["stdout"], up
    assert "checkpoint: confirmed" in up["stdout"]
    ops = fake.http[n:]
    assert "CommentCreate" not in ops and "IssueCreate" not in ops and "IssueUpdate" not in ops
    assert ops.count("AttachmentCreate") == 2   # one record write per upgraded comment, nothing else
    assert {i: (x["title"], x["description"]) for i, x in fake.issues.items()} == issues
    assert set(fake.comments) == comments
    assert _index(fake, other)[str(c)] == index[str(c)]   # untouched
    entry = _index(fake, card)[str(b)]
    assert (entry["a"], entry["t"]) == ("bravo/operator", T2)
    n = len(fake.http)
    again = cli("linear-sync", "--attribution-upgrade")
    assert "upgraded=0 already=2 refused=1" in again["stdout"], again
    assert "AttachmentCreate" not in fake.http[n:]
    _cold(tmp_path, monkeypatch)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0 and "completeness=matched-to-checkpoint" in step["stdout"], step
    assert _who(_show(card)) == [(a, "alpha-bot", T1, "matched-to-checkpoint"),
                                 (b, "bravo/operator", T2, "matched-to-checkpoint")]
    assert _who(_show(other)) == [(c, None, None, None)]   # legacy: unknown, as before


def test_upgrade_lost_reply_retries_without_duplicates(tmp_path, monkeypatch):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, attribution=False)
    _enable(fake)
    fake.lose.add("AttachmentCreate")
    first = cli("linear-sync", "--attribution-upgrade")
    assert first["exit"] == 3 and "uncertain" in first["stdout"], first
    witness = cp.read(cp._path(kb.kanban_db_path().resolve()))
    assert witness["state"] == "pending"   # never certified while the provider write is unknown
    n = len(fake.comments)
    second = cli("linear-sync", "--attribution-upgrade")
    assert second["exit"] == 0 and "refused=0 uncertain=0" in second["stdout"], second
    assert len(fake.comments) == n and len(_index(fake, card)) == 2
    assert cp.read(cp._path(kb.kanban_db_path().resolve()))["state"] == "clean"
    _cold(tmp_path, monkeypatch)
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    assert [p for *_, p in _who(_show(card))] == ["matched-to-checkpoint"] * 2


def test_upgrade_refuses_changed_index_and_pending_local_work(tmp_path, monkeypatch):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, attribution=False)
    _enable(fake)
    _index(fake, card)[str(a)]["1"] = lt.comment_entry("x", "other")["1"]   # no blind overwrite
    with contextlib.closing(kb.connect()) as conn:
        _comment(conn, card, "delta", T3)   # pending local change
    held = cli("linear-sync", "--attribution-upgrade")
    assert held["exit"] == 3 and "run an ordinary linear-sync first" in held["stdout"], held
    cli("linear-sync")
    up = cli("linear-sync", "--attribution-upgrade")
    assert up["exit"] == 3 and f"comment {a}: refused: comment_index_mismatch" in up["stdout"], up
    assert "a" not in _index(fake, card)[str(a)]
