"""A recovery checkpoint on a board whose history was left out (t_0a2d99f7).

A link with one included and one excluded end is withheld by the outbound side: never sent, never acknowledged. The
checkpoint certifies exactly that set (a count per kind and one digest, no ids) instead of refusing the board. It
still refuses a sent link that crosses and an excluded card that gates an included one. Real ``linear-sync`` and
``--rebuild`` against the recorded GraphQL fake; synthetic boards only.
"""
import contextlib
import hashlib
import json
import sqlite3
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_checkpoint as cp
from tests.hermes_cli.test_kanban_linear_active_first import _done, _sent_cards, _sent_links
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched, refused
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _meta, _mutations, _proofs, pilot
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

LINE = "links: withheld=4 (after-merge=1, blocks=1, derived-from=2)"


def _witness():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))


def _board(tmp_path, monkeypatch, *, history=True):
    """Included a, b, c (a gates b); closed history x, y, z never sent. One withheld link of each gating kind onto a
    closed child, one derived-from in each direction, and one link wholly inside the history."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        send: deferred\n")
        ids = {n: kb.create_task(conn, title=f"{w} card") for n, w in
               zip("abcxyz" if history else "abc", ("alpha", "bravo", "charlie", "delta", "echo", "oscar"))}
        kb.link_tasks(conn, ids["a"], ids["b"])
        if history:
            for parent, child, kind in (("a", "x", "blocks"), ("b", "x", "after-merge"), ("y", "a", "derived-from"),
                                        ("c", "z", "derived-from"), ("y", "x", "derived-from")):
                kb.link_tasks(conn, ids[parent], ids[child], kind=kind)
            _done(conn, ids["x"], ids["y"], ids["z"])
    return fake, ids


def _synced():
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert _witness()["state"] == "clean"
    return step


def _cold_line(tmp_path, monkeypatch, name="blank"):
    """The recovery line of a rebuild in a home that holds only the config and the witness."""
    with monkeypatch.context() as ctx:
        (tmp_path / name).mkdir()
        cold(tmp_path / name, ctx)
        out = matched()["stdout"]
        assert not kb.kanban_db_path().exists()
    return out


def test_withheld_links_are_certified_and_a_blank_home_rebuild_matches(tmp_path, monkeypatch):
    fake, ids = _board(tmp_path, monkeypatch)
    dry = cli("linear-sync", "--dry-run")
    assert LINE in dry["stdout"].splitlines(), dry
    step = _synced()
    assert LINE in step["stdout"].splitlines(), step
    held = _witness()["withheld"]
    assert held["kinds"] == {"after-merge": 1, "blocks": 1, "derived-from": 2}   # the dry run's own counts
    assert "excluded" not in _witness()                                          # no history card was ever mapped
    # History never left the board, and the witness names none of it.
    raw = cp._path(kb.kanban_db_path().resolve()).read_text() + json.dumps(fake.requests)
    assert not [n for n in "xyz" if ids[n] in raw]
    assert set(_sent_links(fake)) == {f"{ids['a']}>{ids['b']}"}
    assert "excluded=0 withheld=4 " in _cold_line(tmp_path, monkeypatch)


def test_a_changed_withheld_set_is_pending_until_synced_again(tmp_path, monkeypatch):
    fake, ids = _board(tmp_path, monkeypatch)
    _synced()
    first, n = _witness()["withheld"], len(fake.requests)
    with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:   # an unsupported writer cannot add one
        with pytest.raises(sqlite3.OperationalError, match="checkpoint_dirty"):
            raw.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'derived-from')",
                        (ids["c"], ids["x"]))
    assert _witness()["state"] == "clean"
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, ids["c"], ids["x"], kind="derived-from")
    assert _witness()["state"] == "pending" and "withheld" not in _witness()
    refused("checkpoint is pending")
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        refused("checkpoint is pending")
    _synced()
    second = _witness()["withheld"]
    assert second["kinds"] == {"after-merge": 1, "blocks": 1, "derived-from": 3}
    assert second["digest"] != first["digest"] and _mutations(fake, n) == []
    # The same counts over another link are another set.
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, ids["c"], ids["x"])
        kb.link_tasks(conn, ids["b"], ids["z"], kind="derived-from")
    assert _witness()["state"] == "pending"
    _synced()
    assert _witness()["withheld"]["kinds"] == second["kinds"]
    assert _witness()["withheld"]["digest"] != second["digest"] and _mutations(fake, n) == []


@pytest.mark.parametrize("case", ["count", "digest", "dropped"])
def test_an_altered_withheld_certificate_refuses_the_rebuild(tmp_path, monkeypatch, case):
    _board(tmp_path, monkeypatch)
    _synced()
    path = cold(tmp_path, monkeypatch)
    obj = cp.read(path)
    if case == "count":
        obj["withheld"]["kinds"]["derived-from"] = 1
    elif case == "digest":
        obj["withheld"]["digest"] = "0" * 64
    else:
        del obj["withheld"]
    cp._store(path, obj)
    refused("inventory does not match checkpoint")


@pytest.mark.parametrize("kind", kb.GATING_LINK_KINDS)
def test_an_excluded_card_gating_an_included_one_is_refused_by_name(tmp_path, monkeypatch, kind):
    # The cohort rule admits every required parent, so this needs a broken cohort: the walk is taken out.
    fake, ids = _board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_links SET kind = ? WHERE parent_id = ? AND child_id = ?", (kind, ids["y"], ids["a"]))
    monkeypatch.setattr(cap, "LINEAR_EXCLUDED_SELECT", "SELECT x.card FROM kanban_linear_out_excluded x JOIN tasks t "
                        f"ON t.id = x.card WHERE t.status IN ({cap._INACTIVE_SQL})")
    monkeypatch.setattr(cap, "_POINT_INCLUDED", f"SELECT 1 FROM tasks WHERE id = ? AND status NOT IN ({cap._INACTIVE_SQL})")
    step = cli("linear-sync")
    assert f"checkpoint: unavailable: link {ids['y']}>{ids['a']}: excluded parent gates an included card" \
        in step["stdout"], step
    assert _witness()["state"] == "pending"
    refused("checkpoint is pending")


@pytest.mark.parametrize("cross", ["from_excluded", "into_excluded"])
def test_a_sent_link_that_now_crosses_is_refused(tmp_path, monkeypatch, cross):
    fake, a, b, x, _ = pilot(tmp_path, monkeypatch, cross=cross)
    parent, child = (x, b) if cross == "from_excluded" else (b, x)
    key = f"{parent}>{child}"
    step = cli("linear-sync", "--checkpoint-bootstrap")   # it never settles: the captured revision stays open
    assert step["exit"] == 3 and "local changes" in step["stdout"], step
    # With that revision and the provider's record both gone, the mapping alone still refuses.
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM kanban_capture_dirty WHERE kind = 'link' AND key = ?", (key,))
    _meta(fake, child)["links"].pop(key)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 3 and f"link {key}: crosses the excluded identity set" in step["stdout"], step
    assert _proofs() == 0 and _witness()["state"] == "pending"


@pytest.mark.parametrize("how", ["reopen", "prerequisite"])
def test_a_card_that_comes_back_in_takes_its_links_out_of_the_withheld_set(tmp_path, monkeypatch, how):
    fake, ids = _board(tmp_path, monkeypatch)
    _synced()
    before = _witness()["withheld"]
    with contextlib.closing(kb.connect()) as conn:
        if how == "reopen":
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (ids["x"],))
        else:
            kb.link_tasks(conn, ids["y"], ids["b"])   # closed history that now gates an included card
    assert _witness()["state"] == "pending"
    refused("checkpoint is pending")
    step = _synced()
    back = ids["x"] if how == "reopen" else ids["y"]
    assert back in _sent_cards(fake)
    # Its links to included cards are sent; its link to the rest of the history is what is withheld now.
    sent = {f"{ids[p]}>{ids[c]}" for p, c in (("a", "b"), *((("a", "x"), ("b", "x")) if how == "reopen"
                                                          else (("y", "a"), ("y", "b"))))}
    assert set(_sent_links(fake)) == sent
    kinds = {"derived-from": 3} if how == "reopen" else {"after-merge": 1, "blocks": 1, "derived-from": 2}
    if how == "reopen":
        assert "links: withheld=3 (derived-from=3)" in step["stdout"].splitlines(), step
    assert _witness()["withheld"]["kinds"] == kinds and _witness()["withheld"]["digest"] != before["digest"]
    assert f"excluded=0 withheld={sum(kinds.values())} " in _cold_line(tmp_path, monkeypatch)
    # Nothing withheld is no field at all.
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id IN (?, ?, ?)", (ids["x"], ids["y"], ids["z"]))
    _synced()
    assert "withheld" not in _witness() and len(_sent_links(fake)) == (6 if how == "reopen" else 7)
    assert "excluded=0 withheld=0 " in _cold_line(tmp_path, monkeypatch, "blank2")


def test_a_witness_without_the_field_keeps_verifying_as_zero_withheld(tmp_path, monkeypatch):
    # An existing checkpoint (written before the field): same bytes, same digest formula, no reformat.
    seen = []
    digest = cp.digest

    def recorded(witness, rows):
        rows = list(rows)
        seen.append((witness, rows))
        return digest(witness, rows)

    monkeypatch.setattr(cp, "digest", recorded)
    _board(tmp_path, monkeypatch, history=False)
    _synced()
    witness, rows = seen[-1]
    h = hashlib.sha256(cp._json([cp.DOMAIN, witness["scope"], witness["incarnation"], witness["generation"]]) + b"\n")
    for row in sorted(cp._json(r) for r in rows):
        h.update(row + b"\n")
    obj = _witness()
    assert obj["digest"] == h.hexdigest()
    assert set(obj) == {"version", "scope", "incarnation", "file", "generation", "state", "digest", "serial"}
    before = cp._path(kb.kanban_db_path().resolve()).read_bytes()
    _synced()
    assert cp._path(kb.kanban_db_path().resolve()).read_bytes() == before
    assert "excluded=0 withheld=0 " in _cold_line(tmp_path, monkeypatch)
    with monkeypatch.context() as ctx:   # no witness at all: nothing says what was withheld
        cold(tmp_path, ctx, copy=False)
        assert "withheld=unknown completeness=unknown" in cli("linear-sync", "--rebuild")["stdout"]


def test_what_may_be_withheld():
    def held(*links, sent=()):
        return cp._withheld(links, {"x", "y", "gone"}, {"a", "b"}, {("link", k): "r" for k in sent}, {"a", "b", "x", "y"})

    assert held(("a", "b", "blocks"), ("x", "y", "blocks"), ("x", "nowhere", "blocks")) == {}
    # A NULL kind is the default kind, and order does not matter.
    one = held(("a", "x", None), ("y", "b", "derived-from"))
    assert one == held(("y", "b", "derived-from"), ("a", "x", "blocks"))
    assert one["kinds"] == {"blocks": 1, "derived-from": 1}
    assert one["digest"] != held(("a", "x", "after-merge"), ("y", "b", "derived-from"))["digest"]
    for link, why in ((("x", "a", None), "gates an included card"), (("x", "a", "after-merge"), "gates an included card"),
                      (("a", "x", "other"), "invalid link kind"), (("a", "gone", "derived-from"), "missing card")):
        with pytest.raises(cp.CheckpointError, match=why):
            held(link)
    for link in (("a", "x", "derived-from"), ("x", "a", "derived-from")):
        with pytest.raises(cp.CheckpointError, match="crosses the excluded identity set"):
            held(link, sent=(f"{link[0]}>{link[1]}",))


def test_the_witness_rejects_a_malformed_withheld_field(tmp_path):
    path = tmp_path / "w"
    base = {"version": cp.FORMAT, "scope": ["default", "w", "t", "n"], "incarnation": uuid.uuid4().hex, "file": [1, 1],
            "generation": 1, "state": "clean", "digest": "a" * 64, "serial": uuid.uuid4().hex}
    good = {"kinds": {"blocks": 1}, "digest": "b" * 64}
    for bad in (None, [], {}, {**good, "extra": 1}, {**good, "kinds": {}}, {**good, "kinds": {"blocks": 0}},
                {**good, "kinds": {"blocks": True}}, {**good, "kinds": {"other": 1}}, {**good, "digest": "b"}):
        path.write_text(json.dumps({**base, "withheld": bad}))
        with pytest.raises(cp.CheckpointError):
            cp.read(path)
    path.write_text(json.dumps({**base, "state": "pending", "digest": None, "withheld": good}))
    with pytest.raises(cp.CheckpointError):   # a certificate only beside the digest that binds it
        cp.read(path)
    path.write_text(json.dumps({**base, "withheld": good}))
    assert cp.read(path)["withheld"] == good
