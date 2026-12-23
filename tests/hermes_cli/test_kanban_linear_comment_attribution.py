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

def _witness():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))["state"]


def _receipts():
    with contextlib.closing(kb.connect()) as conn:
        return {k for (k,) in conn.execute(f"SELECT key FROM {cp.PROOF} WHERE kind='comment'")}


def test_upgrade_is_explicit_idempotent_grouped_and_covers_both_legacy_cases(tmp_path, monkeypatch):
    fake, card, other, (a, b, c) = _board(tmp_path, monkeypatch, attribution=False)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id=?", (b,))   # retained before the upgrade
    assert cli("linear-sync")["exit"] == 0
    # legacy {id, h}: one whose h agrees with the bytes, one whose historical h differs (same exact bytes)
    index, other_index = _index(fake, card), _index(fake, other)
    index[str(a)] = {"id": index[str(a)]["id"], "h": lt.comment_hash(BODY)}
    other_index[str(c)] = {"id": other_index[str(c)]["id"], "h": "Z" * 43}
    _config(ATTR)
    issues, comments = deepcopy({i: (x["title"], x["description"]) for i, x in fake.issues.items()}), set(fake.comments)
    plain = cli("linear-sync")   # an ordinary sync never upgrades
    assert plain["exit"] == 0 and "a" not in _index(fake, card)[str(b)]
    fake.comment_page = 1   # the per-issue comment listing is paged
    n = len(fake.http)
    up = cli("linear-sync", "--attribution-upgrade")
    assert up["exit"] == 0 and "upgraded=3 already=0 refused=0 uncertain=0" in up["stdout"], up
    assert "checkpoint: confirmed" in up["stdout"]
    ops = fake.http[n:]
    assert "CommentCreate" not in ops and "IssueCreate" not in ops and "IssueUpdate" not in ops
    assert ops.count("AttachmentCreate") == 2   # ONE record write per card, not per comment
    # measured request cost: a card costs 1 issue read + its comment pages, the write, then the same reads again
    per_card = {card: 2, other: 1}   # comments per card at comment_page=1
    assert len(ops) == sum(1 + pages + 1 + 1 + pages for pages in per_card.values()), ops
    assert {i: (x["title"], x["description"]) for i, x in fake.issues.items()} == issues
    assert set(fake.comments) == comments
    assert (_index(fake, card)[str(a)]["a"], _index(fake, card)[str(b)]["t"]) == ("alpha-bot", T2)
    assert _index(fake, other)[str(c)]["a"] == "charlie" and "h" not in _index(fake, other)[str(c)]
    n = len(fake.http)
    again = cli("linear-sync", "--attribution-upgrade")
    assert again["exit"] == 0 and "upgraded=0 already=3" in again["stdout"], again
    assert "AttachmentCreate" not in fake.http[n:]
    _cold(tmp_path, monkeypatch)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0 and "completeness=matched-to-checkpoint" in step["stdout"], step
    assert _who(_show(card)) == [(a, "alpha-bot", T1, "matched-to-checkpoint"),
                                 (b, "bravo/operator", T2, "matched-to-checkpoint")]
    assert _who(_show(other)) == [(c, "charlie", T3, "matched-to-checkpoint")]


@pytest.mark.parametrize("case", ["changed_body", "unknown_shape", "other_id", "float_time", "bool_time",
                                  "other_author"])
def test_upgrade_refuses_changed_body_and_unknown_shapes_untouched(tmp_path, monkeypatch, case):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, attribution=False)
    _config(ATTR)
    index = _index(fake, card)
    cid = index[str(a)]["id"]
    if case == "changed_body":   # legacy locator, but the provider bytes are not the local bytes
        index[str(a)] = {"id": cid, "h": lt.comment_hash(BODY)}
        fake.comments[cid]["body"] = BODY + " (edited)"
        want = "comment_body_mismatch"
    elif case == "unknown_shape":
        index[str(a)] = {"id": cid, "h": lt.comment_hash(BODY), "x": 1}
        want = "comment_index_mismatch"
    elif case == "other_id":
        index[str(a)] = {"id": index[str(b)]["id"], "h": lt.comment_hash(BODY)}
        want = "comment_index_mismatch"
    elif case in ("float_time", "bool_time"):   # equal-valued, wrong type: never "already", never overwritten
        index[str(a)] = {**index[str(a)], "a": "alpha-bot", "t": float(T1) if case == "float_time" else True}
        want = "comment_index_mismatch"
    else:
        index[str(a)] = {**index[str(a)], "a": "mallory", "t": T1}
        want = "comment_index_mismatch"
    held = deepcopy(index[str(a)])
    up = cli("linear-sync", "--attribution-upgrade")
    assert up["exit"] == 3 and f"comment {a}: refused: {want}" in up["stdout"], up
    assert _index(fake, card)[str(a)] == held   # untouched
    assert _index(fake, card)[str(b)]["a"] == "bravo/operator"   # the card's other comment still upgraded
    # nothing was written for it, so its old receipt stands; a cold rebuild never certifies the changed entry
    _cold(tmp_path, monkeypatch)
    cold = cli("linear-sync", "--rebuild")
    assert cold["exit"] == 3 and "matched-to-checkpoint" not in cold["stdout"], cold


def test_strict_parser_rejects_equal_valued_float_and_bool():
    cid = "00000000-0000-4000-8000-000000000001"
    good = lt.comment_entry(cid, BODY, ("alpha-bot", T1))
    assert lt.entry_is(good, cid, BODY, ("alpha-bot", T1))
    for t in (float(T1), True):
        bad = {**good, "t": t}
        assert bad == good or t is True   # plain == is fooled by the float
        assert not lt.entry_is(bad, cid, BODY, ("alpha-bot", T1))
    assert not lt.entry_is({**lt.comment_entry(cid, BODY), "a": "alpha-bot"}, cid, BODY, None)
    assert not lt.entry_is({"id": cid, "h": lt.comment_hash(BODY), "a": "x", "t": T1}, cid, BODY, ("x", T1))
    assert lt.entry_attribution(lt.comment_entry(cid, BODY)) is None


def test_equal_valued_float_in_provider_entry_never_certifies_recovery(tmp_path, monkeypatch):
    fake, card, _, (a, _, _) = _board(tmp_path, monkeypatch)
    _index(fake, card)[str(a)]["t"] = float(T1)
    _cold(tmp_path, monkeypatch)
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "unsafe or malformed comment attribution" in step["stderr"], step


def test_upgrade_lost_reply_keeps_plain_sync_pending_then_reverifies(tmp_path, monkeypatch):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, attribution=False)
    _config(ATTR)
    assert {str(a), str(b)} <= _receipts()
    issue = next(i for i, x in fake.issues.items() for at in x["attachments"].values()
                 if at["metadata"]["task_id"] == card)
    real, armed = fake._AttachmentCreate, []

    def lose_once(variables):   # the provider applies THIS card's write; its reply is lost (card order is random)
        result = real(variables)
        if variables["input"]["issueId"] == issue and not armed:
            armed.append(1)
            fake.lose.add("AttachmentCreate")
        return result
    fake._AttachmentCreate = lose_once
    first = cli("linear-sync", "--attribution-upgrade")
    assert first["exit"] == 3 and "uncertain" in first["stdout"] and "checkpoint: pending" in first["stdout"], first
    assert _index(fake, card)[str(a)]["a"] == "alpha-bot"   # it did land
    assert not {str(a), str(b)} & _receipts()   # the old receipts went BEFORE the write
    # a plain sync cannot publish the stale clean witness
    plain = cli("linear-sync")
    assert "checkpoint: confirmed" not in plain["stdout"] and _witness() == "pending", plain
    n, writes = len(fake.comments), len(fake.http)
    second = cli("linear-sync", "--attribution-upgrade")
    # the other card's write was answered on the first run; this card's lost one is read back, not rewritten
    assert second["exit"] == 0 and "upgraded=0 already=3 refused=0 uncertain=0" in second["stdout"], second
    assert "checkpoint: confirmed" in second["stdout"] and _witness() == "clean"
    assert len(fake.comments) == n and "AttachmentCreate" not in fake.http[writes:] and "CommentCreate" not in \
        fake.http[writes:]
    _cold(tmp_path, monkeypatch)
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    assert [p for *_, p in _who(_show(card))] == ["matched-to-checkpoint"] * 2


def test_upgrade_refuses_pending_local_work(tmp_path, monkeypatch):
    fake, card, _, (a, b, _) = _board(tmp_path, monkeypatch, attribution=False)
    _config(ATTR)
    with contextlib.closing(kb.connect()) as conn:
        _comment(conn, card, "delta", T3)   # pending local change
    held = cli("linear-sync", "--attribution-upgrade")
    assert held["exit"] == 3 and "run an ordinary linear-sync first" in held["stdout"], held
    assert "a" not in _index(fake, card)[str(a)]


# --- a secret author label: the existing durable refusal (E1) ------------------------------------------------------

KNOWN = "TestOnlyOpaqueValue"   # made up: a credential only process A registered; it fits the label shape


def _process(monkeypatch, *, knows):
    import agent.redact as redact
    monkeypatch.setattr(lt, "_MEMO", {})
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})
    if knows:
        redact.register_credential_redaction_value("mcp:demo.token", KNOWN)
    assert (redact.redact_for_egress(KNOWN) != KNOWN) is knows


def _secret_rows():
    with contextlib.closing(kb.connect()) as conn:
        return [tuple(r) for r in conn.execute("SELECT kind, field FROM kanban_linear_out_secret")]


def _no_label(*steps):
    return all(KNOWN not in s["stdout"] and KNOWN not in s["stderr"] for s in steps)


def test_author_refusal_follows_label_not_original_comment(tmp_path, monkeypatch):
    fake, card, _, _ = _board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        first = _comment(conn, card, KNOWN, T1)
    _process(monkeypatch, knows=True)
    assert cli("linear-sync")["exit"] == 3
    _process(monkeypatch, knows=False)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET author='renamed-bot' WHERE id=?", (first,))
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        second = _comment(conn, card, KNOWN, T2)
    result = cli("linear-sync")
    assert result["exit"] == 3 and f"comment {second}: egress:{lt.SECRET_PATTERN}:author" in result["stdout"]
    assert KNOWN not in fake.sent_text() and _no_label(result)


def test_secret_author_refusal_persists_across_processes_on_ordinary_sync(tmp_path, monkeypatch):
    fake, card, _, _ = _board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        key = _comment(conn, card, KNOWN, T3)
    want = f"comment {key}: egress:{lt.SECRET_PATTERN}:author"
    _process(monkeypatch, knows=True)
    a = cli("linear-sync")
    assert a["exit"] == 3 and want in a["stdout"], a
    assert _secret_rows() == [("comment", "author")]
    _process(monkeypatch, knows=False)   # B: its redactor passes the label
    b = cli("linear-sync")
    assert b["exit"] == 3 and want in b["stdout"], b   # unchanged label and body: still held
    assert KNOWN not in fake.sent_text() and str(key) not in _index(fake, card) and _no_label(a, b)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # a changed label is judged afresh
        conn.execute("UPDATE task_comments SET author='renamed-bot' WHERE id=?", (key,))
    c = cli("linear-sync")
    assert c["exit"] == 0 and _index(fake, card)[str(key)]["a"] == "renamed-bot", c
    assert _secret_rows() == [("comment", "author")]


@pytest.mark.parametrize("retained", [False, True])
def test_secret_author_refusal_persists_across_processes_on_upgrade(tmp_path, monkeypatch, retained):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        _config("        recovery_checkpoint: true\n")
        card = kb.create_task(conn, title="alpha card", body="synthetic note")
        key = _comment(conn, card, KNOWN, T1)
        safe = _comment(conn, card, "alpha-bot", T2)
    assert cli("linear-sync")["exit"] == 0   # attribution off: the label never left
    if retained:
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM task_comments WHERE id=?", (key,))
        assert cli("linear-sync")["exit"] == 0
    _config(ATTR)
    want = f"comment {key}: refused: egress:{lt.SECRET_PATTERN}:author"
    _process(monkeypatch, knows=True)
    a = cli("linear-sync", "--attribution-upgrade")
    assert a["exit"] == 3 and want in a["stdout"], a
    assert _secret_rows() == [("comment", "author")]
    _process(monkeypatch, knows=False)
    b = cli("linear-sync", "--attribution-upgrade")
    assert b["exit"] == 3 and want in b["stdout"] and "already=1" in b["stdout"], b
    assert "a" not in _index(fake, card)[str(key)] and _index(fake, card)[str(safe)]["a"] == "alpha-bot"
    assert KNOWN not in fake.sent_text() and _no_label(a, b)


# --- Prism round 2 (11449bc01222) ---------------------------------------------------------------------------------

def test_upgrade_refused_by_size_keeps_receipts_and_writes_nothing(tmp_path, monkeypatch):
    """bf0319acf8b6: the real large-board size check refuses the record BEFORE any receipt is dropped."""
    fake, card, other, (a, b, c) = _board(tmp_path, monkeypatch, attribution=False)
    _config(ATTR)
    held = _receipts()
    assert {str(a), str(b), str(c)} <= held
    real = lt.LinearTransport._put_meta
    monkeypatch.setattr(lt, "LARGE_METADATA_BYTES", 1)

    def large(self, issue_id, card_id, meta, **kw):   # this card's record exceeds the large-board cap
        if card_id != card:
            return real(self, issue_id, card_id, meta, **kw)
        was, self.large = self.large, True
        try:
            return real(self, issue_id, card_id, meta, **kw)
        finally:
            self.large = was
    monkeypatch.setattr(lt.LinearTransport, "_put_meta", large)
    index = deepcopy(_index(fake, card))
    n = len(fake.http)
    up = cli("linear-sync", "--attribution-upgrade")
    assert up["exit"] == 3 and f"card {card}: refused: {lt.METADATA_TOO_LARGE}" in up["stdout"], up
    assert fake.http[n:].count("AttachmentCreate") == 1   # the other card only
    assert _index(fake, card) == index and _receipts() == held   # nothing written, no evidence dropped
    assert "checkpoint: confirmed" in up["stdout"] and _witness() == "clean", up
    _cold(tmp_path, monkeypatch)
    assert cli("linear-sync", "--rebuild")["exit"] == 0
    assert _who(_show(card)) == [(a, None, None, None), (b, None, None, None)]
    assert _who(_show(other)) == [(c, "charlie", T3, "matched-to-checkpoint")]


def test_transport_refuses_upgrade_without_destination_approval():
    """db3c33f13011: the transport itself refuses, whatever the caller checked."""
    from types import SimpleNamespace
    with pytest.raises(lt.TransportRefused, match="attribution_not_approved"):
        lt.LinearTransport.upgrade_attribution(SimpleNamespace(attribution=False), "t_x", ["1"], lambda keys: None)


def test_secret_author_refusal_survives_unenrol_and_reenrol(tmp_path, monkeypatch):
    """8e33090d6004: unenrol keeps the E1 rows live with the remote id map, so a re-enrol of the same file in a
    process that does not know the value still refuses the unchanged label."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        _config("        recovery_checkpoint: true\n")
        card = kb.create_task(conn, title="alpha card", body="synthetic note")
        key = _comment(conn, card, KNOWN, T1)
        safe = _comment(conn, card, "alpha-bot", T2)
    assert cli("linear-sync")["exit"] == 0   # attribution off: the label never left
    _config(ATTR)
    _process(monkeypatch, knows=True)
    a = cli("linear-sync", "--attribution-upgrade")
    assert a["exit"] == 3 and f"comment {key}: refused: egress:{lt.SECRET_PATTERN}:author" in a["stdout"], a
    assert cli("linear-unenrol")["exit"] == 0
    assert _secret_rows() == [("comment", "author")]   # kept live, not archived
    _process(monkeypatch, knows=False)   # B: its redactor passes the label
    b = cli("linear-sync")   # re-enrols the same file
    assert f"comment {key}: egress:{lt.SECRET_PATTERN}:author" in b["stdout"], b
    c = cli("linear-sync", "--attribution-upgrade")
    assert KNOWN not in fake.sent_text() and "a" not in _index(fake, card)[str(key)] and _no_label(a, b, c)
    assert _secret_rows() == [("comment", "author")]
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # a changed label is judged afresh
        conn.execute("UPDATE task_comments SET author='renamed-bot' WHERE id=?", (key,))
    assert cli("linear-sync")["exit"] == 0   # an ordinary sync never upgrades an existing entry
    d = cli("linear-sync", "--attribution-upgrade")
    assert d["exit"] == 0 and _index(fake, card)[str(key)]["a"] == "renamed-bot", d
    assert _index(fake, card)[str(safe)]["a"] == "alpha-bot" and _secret_rows() == [("comment", "author")]
