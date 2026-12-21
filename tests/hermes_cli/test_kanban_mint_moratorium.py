"""Mint moratorium: a flag file stops the DENY-LISTED producers minting NEW cards (t_fb98bedc, t_74e34bfc).

Ace 2026-11-08: the mass-filing producers create no new kanban card; sending a finding back to the card that owns it
stays allowed. Ace 2026-12-21 (Discord msg 1584577169643012249): the stop was meant for those sources only; an
intentional source (the operator dispatching workers from a chat) must not be stopped. Pinned here: with
``<kanban root>/state/kanban-mint-moratorium`` present a ``created_by`` on ``kanban.mint_moratorium.denied_creators``
(exact, or ``prefix*``) is refused before any insert and the refusal is ledgered; an unlisted creator, humans, the
operator names, ``<profile>/operator``, delegate_task's spawn creator and worker-created cards are not, even when
listed; a re-mint that returns an existing card is not refused; ``--force`` mints and ledgers; edits to an existing
card are unaffected; signature dedup keeps its own predicate.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _flag_on():
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()
    return flag


def _rows(conn):
    p = kb.mint_cap_ledger_path(conn)
    if p is None or not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def test_flag_refuses_automated_creator_before_insert_and_ledgers(kanban_home):
    _flag_on()
    with kb.connect() as conn:
        with pytest.raises(kb.MintMoratoriumError):
            kb.create_task(conn, title="noise " * 40, created_by="gh-webhook-sweep")
        assert _count(conn) == 0
        rows = _rows(conn)
    assert [(r["outcome"], r["created_by"]) for r in rows] == [("moratorium_refused", "gh-webhook-sweep")]
    assert rows[0]["title"] == ("noise " * 40)[:120]


def test_no_flag_allows_automated_creator(kanban_home):
    with kb.connect() as conn:
        t = kb.create_task(conn, title="a", created_by="noise-census")
        assert kb.get_task(conn, t) is not None
        assert _rows(conn) == []


@pytest.mark.parametrize("by", ["user", "operator", "apollo", "aegis", "human:ace", "", None,
                                "apollo/operator", "aegis/operator", kb.DELEGATE_SPAWN_DEFAULT_CREATOR])
def test_humans_and_operator_unaffected(kanban_home, by):
    _flag_on()
    with kb.connect() as conn:
        assert kb.create_task(conn, title="h", created_by=by)


def test_worker_created_card_unaffected(kanban_home):
    _flag_on()
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="p", created_by="user")
        assert kb.create_task(conn, title="child", created_by="daedalus-opus", creator_task_id=parent)
        # A worker follow-up is admitted even when its creator name is on the list.
        assert kb.create_task(conn, title="child 2", created_by="sendback", creator_task_id=parent)


def test_idempotent_remint_returning_existing_card_is_not_refused(kanban_home):
    with kb.connect() as conn:
        t = kb.create_task(conn, title="a", created_by="main-tip-red", idempotency_key="k:1")
        s = kb.create_task(conn, title="b", created_by="main-tip-red", signature="sig:1")
        _flag_on()
        assert kb.create_task(conn, title="a", created_by="main-tip-red", idempotency_key="k:1") == t
        assert kb.create_task(conn, title="b", created_by="main-tip-red", signature="sig:1") == s
        assert _rows(conn) == []


def test_force_overrides_and_ledgers(kanban_home):
    _flag_on()
    with kb.connect() as conn:
        t = kb.create_task(conn, title="must", created_by="pager-owner-card", force_reason="operator: needed now")
        rows = _rows(conn)
        ev = [e.payload for e in kb.list_events(conn, t) if e.kind == "moratorium_forced"]
    assert [(r["outcome"], r["task_id"], r["reason"], r["created_by"]) for r in rows] == [
        ("moratorium_forced", t, "operator: needed now", "pager-owner-card")]
    assert ev == [{"created_by": "pager-owner-card", "reason": "operator: needed now"}]


def test_comment_reopen_and_sendback_on_existing_card_unaffected(kanban_home):
    with kb.connect() as conn:
        reopened = kb.create_task(conn, title="owner a", created_by="landing-queue")
        sent_back = kb.create_task(conn, title="owner b", assignee="alpha", created_by="landing-queue")
        _flag_on()
        before = _count(conn)
        kb.add_comment(conn, reopened, "prism-route", "finding: send back")
        assert kb.claim_task(conn, reopened) is not None
        assert kb.complete_task(conn, reopened, summary="done")
        ok, why = kb.reopen_task(conn, reopened, actor="prism-route", reason="CI red on its PR")
        assert ok, why
        assert kb.claim_task(conn, sent_back) is not None
        assert kb.request_review(conn, sent_back, summary="ready", force=True)
        ok, why = kb.request_changes(conn, sent_back, reason="fix the finding", claimer="apollo",
                                     operator="apollo: moratorium test send-back")
        assert ok, why
        assert _count(conn) == before
        assert _rows(conn) == []


def _set_denied(home, entries):
    import yaml

    (home / "config.yaml").write_text(yaml.safe_dump({"kanban": {"mint_moratorium": {"denied_creators": entries}}}))


@pytest.mark.parametrize("by", sorted(kb.MINT_MORATORIUM_DEFAULT_DENIED))
def test_every_default_listed_creator_is_refused(kanban_home, by):
    _flag_on()
    with kb.connect() as conn:
        with pytest.raises(kb.MintMoratoriumError):
            kb.create_task(conn, title="x", created_by=by)


@pytest.mark.parametrize("by", ["noise-census", "main-tip-red", "linear-intake", "default-worker", "default"])
def test_unlisted_creator_is_admitted_with_the_flag_set(kanban_home, by):
    """The t_74e34bfc change: an automated creator that is not on the list now mints."""
    _flag_on()
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", created_by=by)
        assert _rows(conn) == []


def test_error_names_the_list_and_the_config_key(kanban_home):
    _flag_on()
    with kb.connect() as conn:
        with pytest.raises(kb.MintMoratoriumError) as exc:
            kb.create_task(conn, title="x", created_by="detached-run")
    msg = str(exc.value)
    assert kb.MINT_MORATORIUM_CONFIG_KEY in msg
    assert all(name in msg for name in kb.MINT_MORATORIUM_DEFAULT_DENIED)


def test_configured_list_replaces_the_default(kanban_home):
    _set_denied(kanban_home, ["noise-census"])
    _flag_on()
    with kb.connect() as conn:
        with pytest.raises(kb.MintMoratoriumError):
            kb.create_task(conn, title="x", created_by="noise-census")
        assert kb.create_task(conn, title="y", created_by="pager-owner-card")  # no longer listed


def test_prefix_pattern(kanban_home):
    _set_denied(kanban_home, ["fleetreview-*"])
    _flag_on()
    with kb.connect() as conn:
        for by in ("fleetreview-route", "fleetreview-family-outage-watch", "FleetReview-New"):
            with pytest.raises(kb.MintMoratoriumError):
                kb.create_task(conn, title=by, created_by=by)
        assert kb.create_task(conn, title="z", created_by="fleetreview")  # the prefix is "fleetreview-"


@pytest.mark.parametrize("by", ["apollo/operator", "aegis/operator", "operator", "apollo",
                                kb.DELEGATE_SPAWN_DEFAULT_CREATOR, "human:ace"])
def test_operator_shaped_creators_admitted_even_when_listed(kanban_home, by):
    _set_denied(kanban_home, [by, "*", "apollo*", "*/operator"])
    _flag_on()
    with kb.connect() as conn:
        assert kb.create_task(conn, title="o", created_by=by)
        with pytest.raises(kb.MintMoratoriumError):  # the same list still refuses an ordinary creator
            kb.create_task(conn, title="n", created_by="noise-census")


def test_empty_list_denies_nobody(kanban_home):
    _set_denied(kanban_home, [])
    _flag_on()
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", created_by="pager-owner-card")


def test_bad_value_or_unreadable_config_falls_back_to_the_default_list(kanban_home, monkeypatch):
    _set_denied(kanban_home, 7)
    assert kb.mint_moratorium_denied_creators() == kb.MINT_MORATORIUM_DEFAULT_DENIED

    def boom(*a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(kb, "_kanban_review_setting", boom)
    assert kb.mint_moratorium_denied_creators() == kb.MINT_MORATORIUM_DEFAULT_DENIED


@pytest.mark.parametrize("bad", ["noise-census", {"noise-census": True}, ["noise-census", 7], 7, ["", "   "]],
                         ids=["scalar-string", "mapping", "mixed-list", "number", "blank-strings"])
def test_value_that_is_not_a_list_of_strings_falls_back_to_the_default_and_warns(kanban_home, bad, caplog):
    """A scalar string must not become a one-entry list: that would admit every other default-listed mass filer."""
    _set_denied(kanban_home, bad)
    _flag_on()
    with caplog.at_level("WARNING", logger=kb.__name__):
        assert kb.mint_moratorium_denied_creators() == kb.MINT_MORATORIUM_DEFAULT_DENIED
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and kb.MINT_MORATORIUM_CONFIG_KEY in r.getMessage()]
    assert len(warnings) == 1
    with kb.connect() as conn:
        with pytest.raises(kb.MintMoratoriumError):
            kb.create_task(conn, title="x", created_by="pager-owner-card")  # the default list is in force


def test_explicit_empty_list_is_the_only_way_to_deny_nobody_and_does_not_warn(kanban_home, caplog):
    _set_denied(kanban_home, [])
    with caplog.at_level("WARNING", logger=kb.__name__):
        assert kb.mint_moratorium_denied_creators() == ()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_flag_absent_admits_a_listed_creator(kanban_home):
    with kb.connect() as conn:
        assert kb.create_task(conn, title="x", created_by="pager-owner-card")
        assert _rows(conn) == []


def test_default_config_mirrors_the_code_default():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert tuple(DEFAULT_CONFIG["kanban"]["mint_moratorium"]["denied_creators"]) == kb.MINT_MORATORIUM_DEFAULT_DENIED


@pytest.mark.parametrize("by", ["noise-census", "apollo/operator", "aegis/operator", "default", "gh-webhook-sweep",
                                "user", "operator", "apollo", "aegis", "human:ace", "", None])
def test_signature_dedup_predicate_unchanged(by):
    """Dedup keeps mint_cap_applies: the moratorium admitting operator-shaped creators does not exempt them
    from signature dedup."""
    low = (by or "").strip().lower()
    expected = not (low in {"", "user", "operator", "apollo", "aegis"} or low.startswith("human:"))
    assert kb.mint_cap_applies(by) is expected


def test_signature_dedup_still_reuses_for_an_operator_shaped_creator(kanban_home):
    with kb.connect() as conn:
        a = kb.create_task(conn, title="a", created_by="apollo/operator", signature="sig:op")
        _flag_on()
        assert kb.create_task(conn, title="a again", created_by="apollo/operator", signature="sig:op") == a
