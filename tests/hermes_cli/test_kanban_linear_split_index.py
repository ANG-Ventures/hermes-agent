"""t_e4777f23: ``enrollment_profile: split``, one card's comment index over several attachments. Synthetic, offline, the
fake provider only. Most tests shrink the part size, so a few dozen comments already need several parts; the slow one
runs at the real sizes with 1,500 cards. ``scripts/linear_rehearse.py --cards`` runs a board as large as the cap."""
from __future__ import annotations

import contextlib
import copy
import json
import shutil
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_comment_index as ci
from hermes_cli import kanban_linear_out as lo, kanban_linear_split_index as si, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import Clock
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.linear_busiest_card import MIXED, _ops, _seed
from tests.hermes_cli.test_kanban_linear_comment_index import _index, _set_profile
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_transport import NS
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SPLIT = "        enrollment_profile: split\n"
CHECKPOINT = "        recovery_checkpoint: true\n"
HOT = "t_00000000"
URL = f"{lt.URL_ROOT}{NS}/{HOT}"


@pytest.fixture
def small(monkeypatch):
    """About 18 entries in a part, and as many in a record beside its card."""
    monkeypatch.setattr(si, "PART_CHARS", 1_600)
    monkeypatch.setattr(si, "FULL_CHARS", 1_200)
    monkeypatch.setattr(lt, "LARGE_METADATA_BYTES", 3_000)


def _board(tmp_path, monkeypatch, counts, *, extra="", authors=tuple(MIXED[:7])):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT + ATTR + CHECKPOINT + extra)
    with contextlib.closing(conn):
        _seed(conn, counts, authors=authors, body_first="alpha")
    return fake


def _add(n, card=HOT, first=2 * 10**18):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.executemany("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, 'a', 'late', "
                         "1790000000)", ((first + i, card) for i in range(n)))


def _attachments(fake, card=HOT):
    url = f"{lt.URL_ROOT}{NS}/{card}"
    return next(i["attachments"] for i in fake.issues.values() if url in i["attachments"])


def _stored(fake, card=HOT):
    """The index as the provider holds it, read without the transport: ``(index, parts)``."""
    at, url = _attachments(fake, card), f"{lt.URL_ROOT}{NS}/{card}"
    return si.read(at[url]["metadata"]["comments"],
                   lambda n: at.get(si.part_url(url, n), {}).get("metadata", {}).get("part"), {})


def _expected(card=HOT):
    """The index the board's own rows ask for; a comment with no remote id has no place in it."""
    with contextlib.closing(kb.connect()) as conn:
        return {str(k): lt.comment_entry(lt.linear_id(rid), body, (author, at)) for k, body, author, at, rid in conn.execute(
            "SELECT c.id, c.body, c.author, c.created_at, s.remote_id FROM task_comments c JOIN kanban_linear_out_sent s "
            "ON s.kind = 'comment' AND s.key = CAST(c.id AS TEXT) WHERE c.task_id = ?", (card,))}


def _cold(tmp_path, monkeypatch, *show):
    """``linear-sync --rebuild`` in a blank home with the config and the checkpoint only, then ``show`` there."""
    home, blank = kb.kanban_home(), tmp_path / "blank"
    witness = cp._path(kb.kanban_db_path())
    blank.mkdir()
    shutil.copyfile(home / "config.yaml", blank / "config.yaml")
    shutil.copyfile(witness, blank / witness.name)
    with monkeypatch.context() as m:
        m.setenv("HERMES_HOME", str(blank))
        rebuilt = cli("linear-sync", "--rebuild")
        shown = [cli("show", card, "--json") for card in show]
        text = [cli("show", card)["stdout"] for card in show]
        assert not kb.kanban_db_path().exists()
    return rebuilt, [json.loads(s["stdout"]) for s in shown], text


# --- the layout, with no transport --------------------------------------------------------------------------------
@pytest.mark.parametrize("labels", [None, MIXED, [f"lane-{i}" for i in range(400)]])
def test_growing_index_roundtrips_and_no_write_touches_a_named_slot(small, labels):
    entries = sorted(_index(400, labels=labels, sparse=False).items(), key=lambda kv: int(kv[0]))
    store, most, layout = {}, 0, si.Layout()
    for n in range(0, 401, 9):
        index = dict(entries[:n])
        before = si.read(store["record"], store.get, {}) if store else None
        if before:
            layout.was_read(before[1])
        value, parts = layout.write(index, lambda text: len(text) <= 1_800)
        assert len(value) <= 1_800 and all(len(text) <= si.PART_CHARS for _, text in parts)
        for slot, text in parts:
            store[slot] = text
            if before:   # the run dies here: the record in place still reads as it did
                assert si.read(store["record"], store.get, {}) == before
        store["record"] = value
        got, held = si.read(value, store.get, {})
        assert got == index and all(list(got[k]) == list(index[k]) for k in index)
        most = max([most, *(p.slot for p in held)])
    assert 10 < len(held) < 40 and most < si.MAX_SLOTS


def test_stale_reads_never_free_a_slot(small):
    """Every read but one in seven shows a record from up to three writes ago. Whatever record is in Linear must read."""
    entries = sorted(_index(120, labels=MIXED, sparse=False).items(), key=lambda kv: int(kv[0]))
    store, seen, layout = {}, [], si.Layout()
    for n in range(0, 121, 2):
        index = dict(entries[:n])
        if n % 3 == 0:   # an entry in a full part changes, so parts are given up and their slots used again
            index = {k: {**e, "t": e["t"] + n} for k, e in index.items()}
        value, parts = layout.write(index, lambda text: len(text) <= 1_800)
        for slot, text in parts:
            store[slot] = text
            if seen:
                assert si.read(seen[-1][0], store.get, {}) is not None
        assert si.read(value, store.get, {})[0] == index
        seen.append((value, dict(store)))
        shown, then = seen[-1 if n % 7 == 0 else max(-len(seen), -1 - n % 4)]
        layout.was_read(si.read(shown, then.get, {})[1])


def test_layout_is_stable_and_refuses_what_it_cannot_prove(small):
    index = _index(60, labels=MIXED, sparse=False)
    value, parts = si.plan(index, [], set(), lambda t: len(t) <= 1_800)
    store = dict(parts)
    held = si.read(value, store.get, {})[1]
    assert si.plan(index, held, {p.slot for p in held}, lambda t: len(t) <= 1_800) == (value, [])   # nothing to rewrite
    changed = {**index, "0": {**index["0"], "t": 1}}
    again, rewritten = si.plan(changed, held, {p.slot for p in held}, lambda t: len(t) <= 1_800)
    assert rewritten and not {slot for slot, _ in rewritten} & {p.slot for p in held}
    assert si.read(again, {**store, **dict(rewritten)}.get, {})[0] == changed
    slot, text = parts[0]
    for damaged in ({**store, slot: None}, {**store, slot: text[:-1]}, {**store, slot: dict(parts[1:])[parts[1][0]]}):
        assert si.read(value, damaged.get, {}) is None                       # not the part the record names
    for bad in ("ci3:", value[:-3], value.replace("ci3:", "ci2:"), value + ":", value.replace(".", ":", 1)):
        with pytest.raises(ci.IndexRefused):
            si.read(bad, store.get, {})
    ref = value[4:].partition(",")[0]
    with pytest.raises(ci.IndexRefused):
        si.read(f"ci3:{ref},{ref}:{value.rpartition(':')[2]}", store.get, {})
    with pytest.raises(ci.IndexRefused, match="duplicate_id"):               # an entry both inline and in a part
        si.read(f"ci3:{ref}:{ci.encode({k: index[k] for k in ('0', '59')})[4:]}", store.get, {})


def test_worst_case_part_fits_a_request():
    """64-character labels, a different one on every comment: the most an entry can take."""
    index = _index(6_000, labels=[f"l{i:05d}" + "x" * 58 for i in range(6_000)])
    value, parts = si.plan(index, [], set(), lambda t: len(t) <= lt.LARGE_METADATA_BYTES - lt.LARGE_BODY_CHARS - 400)
    assert len(parts) >= 3 and si.read(value, dict(parts).get, {})[0] == index
    for slot, text in parts:
        wire = {"input": {"issueId": "0" * 36, "url": si.part_url(URL, slot), "title": "kanban card comments",
                          "metadata": {"schema": si.PART_SCHEMA, "task_id": HOT, "part": text}}}
        assert len(json.dumps(wire["input"]["metadata"])) <= lt.LARGE_METADATA_BYTES
        assert lt._request_size("AttachmentCreate", lt.DOCS["AttachmentCreate"], wire) <= lt.LARGE_REQUEST_BYTES
    most = 10_000 * 171 // si.FULL_CHARS + 2
    assert len(si.PREFIX) + most * 68 < si.REFS_RESERVED                      # and the references their reserved room


# --- through the real CLI -----------------------------------------------------------------------------------------
def test_enrol_retry_grow_and_cold_rebuild(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [120, 3, 0])
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "would send cards=3 comments=123" in dry["stdout"] and not fake.issues, dry
    clock = Clock.install(monkeypatch)
    first, _ = clock.sync(cli)
    assert first["exit"] == 0 and "checkpoint: confirmed" in first["stdout"], first
    index, parts = _stored(fake)
    assert index == _expected() and len(index) == 120 and len(parts) >= 5
    assert _stored(fake, "t_00000001")[1] == []                              # a small card has the one attachment
    with contextlib.closing(kb.connect()) as conn:
        assert [tuple(r) for r in conn.execute("SELECT comment_index FROM kanban_linear_out_format")] == [("ci3",)]
        assert lo.linear_gate(conn).claim_refusal(conn, HOT) is None

    before, start = copy.deepcopy((fake.issues, fake.comments)), len(fake.requests)
    assert cli("linear-sync")["exit"] == 0 and _ops(fake, start) == []       # retry: reads only
    assert (fake.issues, fake.comments) == before

    _add(30)
    kept = {p.slot: p.digest for p in parts}
    assert cli("linear-sync")["exit"] == 0
    index, parts = _stored(fake)
    assert index == _expected() and len(index) == 150
    assert sum(kept.get(p.slot) == p.digest for p in parts) >= 5             # full parts are not written again

    rebuilt, (shown,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert rebuilt["exit"] == 0 and "completeness=matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    with contextlib.closing(kb.connect()) as conn:
        want = [tuple(r) for r in conn.execute(
            "SELECT id, body, author, created_at FROM task_comments WHERE task_id = ? ORDER BY id", (HOT,))]
    assert [(c["id"], c["body"], c["author"], c["created_at"]) for c in shown["comments"]] == want


def test_dry_run_of_a_long_card_never_runs_out_of_slots(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [300])
    monkeypatch.setattr(lt, "SPLIT_BATCH", 10)
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "would send cards=1 comments=300" in dry["stdout"] and not fake.issues, dry


@pytest.mark.parametrize("page", [1, 2, 50])
def test_cold_rebuild_joins_parts_over_attachment_pages(tmp_path, monkeypatch, all_assignees_spawnable, small, page):
    """The record, its parts, a part no record names any more and a person's own attachment, on any page."""
    fake = _board(tmp_path, monkeypatch, [90])
    assert cli("linear-sync")["exit"] == 0
    at = _attachments(fake)
    named, free = {p.slot for p in _stored(fake)[1]}, si.MAX_SLOTS - 1
    assert len(named) >= 3 and free not in named
    left = si.part_url(URL, free)
    at[left] = {**at[si.part_url(URL, min(named))], "id": "left-over", "url": left}
    at["https://example.com/x"] = {"id": "theirs", "url": "https://example.com/x", "metadata": {}, "creator": {"id": "p"}}
    fake.attachment_page = page
    rebuilt, (shown,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "matched-to-checkpoint" in rebuilt["stdout"] and len(shown["comments"]) == 90, rebuilt


@pytest.mark.parametrize("landed", [0, 1, 2])
def test_run_that_dies_between_a_part_and_its_record(tmp_path, monkeypatch, all_assignees_spawnable, small, landed):
    """Every attachment in a request of its own, and only ``landed`` of them applied: the card still reads as before, and
    the next run finishes it with no second comment."""
    fake = _board(tmp_path, monkeypatch, [40])
    assert cli("linear-sync")["exit"] == 0
    before = _stored(fake)[0]
    _add(45)
    monkeypatch.setattr(lt, "LARGE_REQUEST_BYTES", 4_000)
    real, seen = fake._AttachmentCreate, []

    def dying(v):
        seen.append(v["input"]["url"])
        if len(seen) > landed:
            raise TimeoutError("synthetic lost request")
        return real(v)
    monkeypatch.setattr(fake, "_AttachmentCreate", dying)
    assert cli("linear-sync")["exit"] == 3 and len(seen) == landed + 1
    assert all(si.is_part_url(url, URL) for url in seen[:landed])            # parts first
    assert _stored(fake)[0] == before
    monkeypatch.setattr(fake, "_AttachmentCreate", real)
    done = cli("linear-sync")
    assert done["exit"] == 0 and "checkpoint: confirmed" in done["stdout"], done
    assert _stored(fake)[0] == _expected() and len(_expected()) == 85 == len(fake.comments)
    creates = [v["input"]["id"] for op, v in fake.requests if op == "CommentCreate"]
    assert len(creates) == len(set(creates)) == 85
    assert "matched-to-checkpoint" in _cold(tmp_path, monkeypatch)[0]["stdout"]


def test_removed_part_holds_its_card_only(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """Somebody deletes an index attachment in Linear: that card is not written over, the others still sync."""
    fake = _board(tmp_path, monkeypatch, [60, 2])
    assert cli("linear-sync")["exit"] == 0
    at = _attachments(fake)
    del at[si.part_url(URL, _stored(fake)[1][0].slot)]
    held = copy.deepcopy(at)
    _add(1)
    _add(1, "t_00000001", first=3 * 10**18)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"pending {HOT}" in step["stdout"] and "t_00000001:" not in step["stdout"], step
    assert at == held and len(_stored(fake, "t_00000001")[0]) == 3
    assert "refused" in cli("linear-sync", "--rebuild")["stderr"]


@pytest.mark.parametrize("before,after", [("split", "compact"), ("split", "large"), ("compact", "split"),
                                          ("large", "split")])
def test_format_drift_is_refused_and_records_stay(tmp_path, monkeypatch, all_assignees_spawnable, before, after):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + f"        enrollment_profile: {before}\n")
    with contextlib.closing(conn):
        _seed(conn, [3])
    assert cli("linear-sync")["exit"] == 0
    stored, start = copy.deepcopy(fake.issues), len(fake.requests)
    _set_profile(after)
    _add(1)
    step = cli("linear-sync")
    assert step["exit"] != 0 and "comment_index_format_mismatch" in step["stdout"] + step["stderr"]
    assert fake.requests[start:] == [] and fake.issues == stored
    with contextlib.closing(kb.connect()) as conn, pytest.raises(lt.TransportRefused, match="format_mismatch"):
        lo.linear_gate(conn).transport.bind(conn)
    # A reader with no board to say which format it is (a cold rebuild) refuses the record itself.
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 3 and "refused" in rebuilt["stderr"], rebuilt
    _set_profile(before)
    assert cli("linear-sync")["exit"] == 0


def test_compact_record_bytes_are_what_they_were(tmp_path, monkeypatch, all_assignees_spawnable):
    """The compact format, as an enrollment made before this profile wrote it: the same bytes for the same rows."""
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + "        enrollment_profile: compact\n" + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [5])
    assert cli("linear-sync")["exit"] == 0
    (url, record), = _attachments(fake).items()
    assert url == URL and record["metadata"]["comments"] == ci.encode(_expected())
    fixed = {"7": {"id": "00000000-0000-4000-8000-000000000001", "1": "A" * 43, "a": "lane-a", "t": 1_700_000_000},
             "9": {"id": "00000000-0000-4000-8000-000000000002", "1": "A" * 43}}
    assert ci.encode(fixed) == (   # printed by the codec of the commit before this profile
        "ci2:AgUBBmxhbmUtYQIHAAAAAAAAQACAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAIDEn9UMAgAAAAAA"
        "AEAAgAAAAAAAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAE")


def test_attribution_upgrade_rewrites_the_parts(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [60])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(ATTR, ""))
    assert cli("linear-sync")["exit"] == 0
    assert all("a" not in e for e in _stored(fake)[0].values())
    cfg.write_text(cfg.read_text() + ATTR)
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 0 and "upgraded=60" in step["stdout"], step
    assert _stored(fake)[0] == _expected()
    assert "matched-to-checkpoint" in _cold(tmp_path, monkeypatch)[0]["stdout"]


# --- past the cap -------------------------------------------------------------------------------------------------
def test_card_past_its_cap_keeps_the_rest_local_and_holds_nothing(tmp_path, monkeypatch, all_assignees_spawnable, small):
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 50)
    fake = _board(tmp_path, monkeypatch, [45, 2])
    assert cli("linear-sync")["exit"] == 0
    _add(12)                                                                 # 5 still go, 7 stay
    for extra, past in ((0, 7), (3, 10)):
        _add(extra, first=4 * 10**18)
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        assert f"{HOT} has {past} past the cap of 50 per card" in step["stdout"], step
        assert len(_stored(fake)[0]) == 50 and _stored(fake)[0] == _expected() and len(fake.comments) == 52
        with contextlib.closing(kb.connect()) as conn:
            assert lo.card_state(conn, HOT) == lo.CONFIRMED and lo.linear_gate(conn).claim_refusal(conn, HOT) is None
        assert cp.read(cp._path(kb.kanban_db_path()))[cp.PAST_CAP]["cards"] == {HOT: past}
    with contextlib.closing(kb.connect()) as conn:                           # the card itself still syncs
        kb.edit_task(conn, HOT, title="alpha card, edited")
    assert cli("linear-sync")["exit"] == 0
    assert next(iter(fake.issues.values()))["title"] == "alpha card, edited"

    rebuilt, (shown, other), (text, _) = _cold(tmp_path, monkeypatch, HOT, "t_00000001")
    assert "completeness=matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert f"comments past the cap of {HOT}: 10, kept on the board only" in rebuilt["stdout"]
    assert shown["recovery"][cp.PAST_CAP] == 10 and len(shown["comments"]) == 50 and "not recovered: 10" in text
    assert cp.PAST_CAP not in other["recovery"]

    for verb in ("linear-unenrol", "linear-sync"):                           # and the board can be enrolled again
        step = cli(verb)
        assert step["exit"] == 0, step
    assert len(fake.comments) == 52 and "10 past the cap" in step["stdout"]


def test_past_cap_field_is_checked_and_bound(tmp_path, monkeypatch, all_assignees_spawnable, small):
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 20)
    _board(tmp_path, monkeypatch, [20])
    assert cli("linear-sync")["exit"] == 0
    _add(4)
    assert cli("linear-sync")["exit"] == 0
    path = cp._path(kb.kanban_db_path())
    good = json.loads(path.read_text())
    path.write_text(json.dumps({**good, cp.PAST_CAP: {**good[cp.PAST_CAP], "cards": {HOT: 3}}}))
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 3 and "does not match checkpoint" in rebuilt["stderr"], rebuilt
    for bad in ({}, {"cards": {}, "digest": "0" * 64}, {"cards": {HOT: 0}, "digest": "0" * 64}, {"cards": {HOT: 1}}):
        path.write_text(json.dumps({**good, cp.PAST_CAP: bad}))
        with pytest.raises(cp.CheckpointError):
            cp.read(path)


def test_admission_bounds(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT)
    with contextlib.closing(conn):
        _seed(conn, [10_000] + [0] * (lo.SPLIT_MAX_CARDS - 1), authors=tuple(f"lane{i}" for i in range(200)))
        # Any number of labels, and of comments: what is past Linear's limit would fit no profile and stays local.
        assert lo._size_refusal(conn, large=True, split=True, attribution=True) is None
        assert f"{lo.SPLIT_MAX_CARDS} active card(s) (cap 675)" in lo._size_refusal(conn, large=True, compact=True)
        assert "(cap 1492)" in lo._size_refusal(conn, large=True)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_ffffffff', 'x', 'ready', 0)")
    step = cli("linear-sync")
    assert step["exit"] == 2 and not fake.issues and "WriteBatch" not in fake.http, step
    assert (f"refused (linear_enrol_too_large): {lo.SPLIT_MAX_CARDS + 1} active card(s) (cap {lo.SPLIT_MAX_CARDS})"
            in step["stderr"]), step


def test_the_checkpoint_of_a_full_board_fits_its_file(tmp_path):
    """The one structure that grows with the cards. A re-enrolment that the quota stops early names every card twice, as
    changed and as unread; here with 150 refused texts, 150 masked ones and 50 cards past the comment cap too."""
    cards = [f"t_{i:08x}" for i in range(lo.SPLIT_MAX_CARDS)]
    texts = [[card, f"comment:{10**9 + i}", "egress:secret_pattern", "0" * 64] for i, card in enumerate(cards[:150])]
    full = {"version": cp.FORMAT, "scope": ["default", "w" * 36, "t" * 36, "n" * 63], "incarnation": "0" * 32,
            "file": [2**63, 2**63], "generation": 10**9, "state": "clean", "digest": "0" * 64, "serial": "0" * 32,
            cp.TEXTS: {"codes": {"egress:secret_pattern": 150}, "texts": texts, "waiting": {}, "issues": {}},
            cp.MASKED: [[card, field, value, 1] for card, field, _, value in texts],
            cp.PAST_CAP: {"cards": dict.fromkeys(cards[:50], 1_000), "digest": "0" * 64},
            cp.AS_OF: {"at": 1_800_000_000, "cards": {card: [1, lo.SPLIT_MAX_COMMENTS, 20] for card in cards},
                       "unread": {"cards": cards, "comments": [], "links": []}}}
    path = tmp_path / "witness.json"
    cp._store(path, full)
    assert cp.read(path) == full


# --- the cold rebuild's own bound -----------------------------------------------------------------------------------
def test_cold_rebuild_reads_more_than_200_pages(tmp_path, monkeypatch, all_assignees_spawnable):
    """It stopped at 200 pages, 10,000 issues of the team, closed ones included."""
    fake = _board(tmp_path, monkeypatch, [0] * 203)
    assert cli("linear-sync")["exit"] == 0
    monkeypatch.setattr(lt, "PAGE", 1)
    start = len(fake.requests)
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert "staged=203" in rebuilt["stdout"] and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert [op for op, _ in fake.requests[start:]].count("RecoveryIssues") == 203


@pytest.mark.slow_test(900, reason="1,500 cards and 2,500 comments on one of them, 100 a run through the real CLI, and a rebuild")
def test_at_the_real_bounds(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _board(tmp_path, monkeypatch, [2_500] + [0] * 1_499)
    first, runs = Clock.install(monkeypatch).sync(cli)
    assert first["exit"] == 0 and "checkpoint: confirmed" in first["stdout"] and runs == 19, first["stderr"][-600:]
    assert f"{HOT} has 600 past the cap of 1900 per card" in first["stdout"]
    assert len(fake.issues) == 1_500 and len(fake.comments) == 1_900 and fake.refused_comments == {"cap": 0, "rate": 0}
    index, _ = _stored(fake)
    assert index == _expected() and len(index) == 1_900
    assert max(size for _, size in fake.wire) <= lt.LARGE_REQUEST_BYTES
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0 and _ops(fake, start) == []
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert "staged=1500 comments=1900" in rebuilt["stdout"] and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
