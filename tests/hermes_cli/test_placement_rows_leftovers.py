"""What was left of the placement rows before records.placement goes on (t_b006a719)."""
import json
import re
import time
from types import SimpleNamespace

import pytest

from hermes_cli import kanban, kanban_attr_backfill as backfill, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_db_dispatch as dispatch, kanban_parser, kanban_pause_hold as pause, kanban_records as records
from hermes_cli import kanban_placement_block as blocks, kanban_placement_failfast as failfast
from hermes_cli import kanban_requires_words as words, kanban_studio_browser_pin as guard
from hermes_cli import kanban_worker_hosts as hosts, kanban_worker_pool as pool
from tests.hermes_cli import test_placement_rows_follow_edits as follow, test_reroute_rows as reroute
from tests.hermes_cli.test_dispatch_from_rows import _plan, card
from tests.hermes_cli.test_kanban_placement_block import _placed_block
from tests.hermes_cli.test_placement_rows_follow_edits import BROWSER, STUDIO_WORK, diffs, need, text, to_body

board, home, studio_card, cfg = follow.board, follow.home, follow.studio_card, reroute.cfg


def edit(tid, body, *flags):
    import argparse
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers())
    return kanban.kanban_command(parser.parse_args(["kanban", "edit", tid, "--body", body, *flags]))


# --- 1: one rule for "removed by hand", before the edit and in it ---------------------------------

@pytest.mark.parametrize("old,new,refused", [
    (BROWSER, "host: studio\n" + BROWSER, True),
    ("host: studio\n" + BROWSER, "host: studio\n" + BROWSER + "more prose", False),   # refused already: it keeps editing
])
def test_the_edit_check_of_a_card_no_row_ever_recorded(board, monkeypatch, capsys, old, new, refused):
    """Prism 46327d2057dd."""
    conn, modes = board
    monkeypatch.setattr(guard, "enabled", lambda: True)
    modes.update(attrs="off", placement="off")
    tid = card(conn, old)
    stored = text(conn, tid)
    modes.update(attrs="shadow", placement="on")
    assert edit(tid, new) == (2 if refused else 0)
    assert ("studio-pin:" in capsys.readouterr().err) == refused
    if refused:
        assert text(conn, tid) == stored and not attrs.read_attrs(conn, tid)
    else:
        assert need(conn, tid).host == "studio" and need(conn, tid).hard == ("browser-session",)


# --- 2: the generated reason follows the work -----------------------------------------------------

@pytest.mark.parametrize("changed", [STUDIO_WORK + "\nskill_view", "# Heading\n" + STUDIO_WORK + "\nskill_view"])
def test_a_refreshed_reason_removed_by_hand_stays_removed(studio_card, changed):
    """Prism 51e2ae976173."""
    conn, tid = studio_card
    first, = attrs.read_attrs(conn, tid, "requires")
    kb.edit_task(conn, tid, body=changed)
    row, = attrs.read_attrs(conn, tid, "requires")
    assert row.reason != first.reason and row.source == "reroute"
    attrs.remove_attr(conn, tid, "requires", "studio-state")
    kb.edit_task(conn, tid, body=changed.removeprefix("# Heading\n") + "\nmore prose")
    assert need(conn, tid).hard == ()


# --- 3, 4: a card whose text retention moved away -------------------------------------------------

def archived(conn, tid, monkeypatch, readable):
    from hermes_cli import kanban_archive_read as archive
    full, stub = text(conn, tid), f"the orig\n[retention-stub: 900 chars moved to {archive.ARCHIVE_NAME} (ghij); more]"
    conn.execute("UPDATE tasks SET body=?, status='done' WHERE id=?", (stub, tid))

    def whole_text(conn, task):
        if readable and task.body == stub:
            task.body = full
        return task
    monkeypatch.setattr(archive, "whole_text", whole_text)
    return stub


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("placement", ["shadow", "on"])
def test_reopening_a_card_keeps_the_rows_of_a_text_it_cannot_read(board, monkeypatch, readable, placement):
    """Prism 4cfc185a4854."""
    conn, modes = board
    modes["placement"] = placement
    tid = card(conn, "requires: docker\nthe original")
    before = attrs.read_attrs(conn, tid)
    archived(conn, tid, monkeypatch, readable)
    assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    assert attrs.read_attrs(conn, tid) == before


def test_rollback_compares_the_whole_text(board, capsys, monkeypatch):
    """Prism 7bbc3d0f50a2."""
    conn, _ = board
    tid = card(conn, "requires: docker\nthe original")
    archived(conn, tid, monkeypatch, True)
    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    attrs.remove_attr(conn, tid, "requires")
    assert to_body(capsys).endswith("different=1\n")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    stored = conn.execute("SELECT body FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    assert "requires: docker" not in stored and stored.endswith("the original")


def test_rollback_counts_a_text_it_cannot_read(board, capsys, monkeypatch):
    """Prism 4a194ef5c9d1: the stub agrees with the rows, the original may not."""
    conn, _ = board
    tid = card(conn, "requires: docker\nthe original")
    archived(conn, tid, monkeypatch, False)
    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    attrs.remove_attr(conn, tid, "requires")
    assert to_body(capsys).endswith("different=1\n")
    out = to_body(capsys, "--apply")
    assert "archived text not readable" in out and out.endswith("different=1\n")


def test_a_card_that_quotes_a_stub_is_no_stub(board, capsys):
    """Prism d8f742812217."""
    conn, modes = board
    modes.update(attrs="off", placement="off")
    tid = card(conn, "requires: docker\nIt says [retention-stub: 9 chars moved to kanban-archive.db (ghij); more]\nwhy?")
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    modes.update(attrs="shadow", placement="on")
    assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    assert need(conn, tid).hard == ("docker",)
    assert to_body(capsys).endswith("different=0\n")


# --- 5: a pin by alias ----------------------------------------------------------------------------

@pytest.mark.parametrize("said", ["ci-a", "runner-alias"])   # the second: Prism e2972be1b24f
def test_deleting_the_line_retires_a_pin_by_alias(board, monkeypatch, said):
    """Prism b653d9006ea5."""
    conn, _ = board
    monkeypatch.setattr(pool, "pin_aliases", lambda *_, **kw: {"runner-alias": "ci-a"})
    tid = card(conn, f"host: {said}\nwork")
    attrs.set_attr(conn, tid, "host", "runner-alias", source="reroute")
    kb.edit_task(conn, tid, body=f"host: {said}\nother work")
    assert "runner-alias" in [r.value for r in attrs.read_attrs(conn, tid, "host")]
    rows = attrs.read_attrs(conn, tid)
    assert attrs.from_attrs(attrs.after_edit(rows, text(conn, tid), "work")).host is None
    kb.edit_task(conn, tid, body="work")
    assert not attrs.read_attrs(conn, tid, "host")


@pytest.fixture
def alias(monkeypatch):
    """``runner-alias`` is a name of ci-a once the test calls this."""
    def known():
        monkeypatch.setattr(pool, "pin_aliases", lambda *_, **kw: {"runner-alias": "ci-a"})
    return known


def test_a_pin_removed_by_alias_stays_removed(board, alias):
    """Prism d7bb67639606: the card's text was never recorded, so the alias was its only pin."""
    conn, modes = board
    alias()
    modes.update(attrs="off", placement="off")
    tid = card(conn, "host: ci-a\nwork")
    modes.update(attrs="shadow", placement="on")
    kb.card_records("attr", ["set", tid, "host", "runner-alias"])
    kb.card_records("attr", ["rm", tid, "host", "runner-alias"])
    rows, by_hand = records.placement_edit_view(conn, tid)
    old = text(conn, tid)
    assert attrs.from_attrs(attrs.after_edit(rows, old, old + "\nmore", by_hand)).host is None
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host is None
    kb.edit_task(conn, tid, body="work")   # the line goes, and the mark with it, under the name it was stored by
    kb.edit_task(conn, tid, body="host: ci-a\nwork")
    assert need(conn, tid).host == "ci-a"


def test_a_pin_removed_before_its_name_became_an_alias_stays_removed(board, alias):
    """Prism 4b808ae731ab."""
    conn, _ = board
    tid = card(conn, "host: runner-alias\nwork")
    assert [r.value for r in attrs.read_attrs(conn, tid, "host")] == ["runner-alias"]
    alias()
    kb.card_records("attr", ["rm", tid, "host", "runner-alias"])
    kb.edit_task(conn, tid, body="host: runner-alias\nother work")
    assert need(conn, tid).host is None


@pytest.mark.parametrize("later", ["alias", "host"])
def test_removing_one_name_of_a_host_leaves_its_other_row(board, alias, later):
    """The mark speaks for the host only when no row of it is left, whichever row is the newer one."""
    conn, modes = board
    alias()
    tid = card(conn, "host: ci-a\nwork")
    kb.card_records("attr", ["set", tid, "host", "runner-alias"])
    if later == "host":
        kb.edit_task(conn, tid, body="work")
        kb.edit_task(conn, tid, body="host: ci-a\nwork")
    kb.card_records("attr", ["rm", tid, "host", "runner-alias"])
    assert need(conn, tid).host == "ci-a"
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-a"
    kb.edit_task(conn, tid, body="work")   # the mark goes with the line here too
    modes.update(attrs="off", placement="off")
    kb.edit_task(conn, tid, body="host: ci-a\nwork")
    modes.update(attrs="shadow", placement="on")
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-a"


@pytest.mark.parametrize("prose_between", [False, True])
@pytest.mark.parametrize("said", ["ci-a", "runner-alias"])
def test_a_line_removed_by_hand_stays_removed_when_the_flag_beside_it_goes(board, alias, said, prose_between):
    """Prism 53f2ffee499e: the code closed the newer row of the host, and that is no word on the text's line."""
    conn, _ = board
    tid = card(conn, f"host: {said}\nwork")   # one name is stored before it is known as an alias
    alias()
    kb.card_records("attr", ["set", tid, "host", {"ci-a": "runner-alias", "runner-alias": "ci-a"}[said]])
    kb.card_records("attr", ["rm", tid, "host", said])
    if prose_between:
        kb.edit_task(conn, tid, body=f"host: {said}\nother work")
    assert need(conn, tid).host in ("ci-a", "runner-alias")   # the flag still pins it
    kb.card_records("attr", ["set", tid, "host", "any"])
    kb.card_records("attr", ["rm", tid, "host", "any"])
    rows, by_hand = records.placement_edit_view(conn, tid)
    old = text(conn, tid)
    assert attrs.from_attrs(attrs.after_edit(rows, old, old + "\nmore", by_hand)).host is None
    kb.edit_task(conn, tid, body=old + "\nmore")
    assert need(conn, tid).host is None
    kb.edit_task(conn, tid, body="work")
    kb.edit_task(conn, tid, body=f"host: {said}\nwork")   # written anew, it counts again
    assert need(conn, tid).host == "ci-a"


# --- 6: shadow compares what the pause gate leaves ------------------------------------------------

@pytest.mark.parametrize("rows_say_so_too", [False, True])
def test_shadow_tells_a_start_the_resume_pin_makes_a_wait(board, monkeypatch, rows_say_so_too):
    """Prism b2b8b4b2f4f4: 16 minutes after the resume the text's Studio pin beats the owed pin to ci-a and the card
    starts here; without a pin row it waits for ci-a."""
    conn, modes = board
    monkeypatch.setattr(pause, "enabled", lambda: True)
    monkeypatch.setattr(dispatch, "_studio_deny_unrouted", lambda *a, **kw: None)
    tid = card(conn, "host: studio\nwork")
    conn.execute("UPDATE tasks SET origin_host='ci-a' WHERE id=?", (tid,))
    if not rows_say_so_too:
        attrs.remove_attr(conn, tid, "host")
    manifest = pause.root() / "ci-a" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({
        "schema": 2, "id": "p1", "host": "ci-a", "phase": "resumed", "resumed_at": int(time.time()) - 16 * 60,
        "units": [{"lane": "kanban", "id": tid, "resume": {"new_run_id": None}}]}))

    def waits(mode, dry):
        modes["placement"] = mode
        return dispatch.dispatch_once(conn, dry_run=dry, reconcile_orphans=False,
                                      spawn_fn=lambda *a, **kw: None).placement_waits.get(tid)

    assert waits("off", True) is None
    assert waits("on", True) == (None if rows_say_so_too else "pool_unavailable")
    assert waits("shadow", False) is None
    assert diffs(conn, tid) == (0 if rows_say_so_too else 1)


# --- 7, 9: the undo a re-route names ---------------------------------------------------------------

def test_the_undo_a_reroute_names_works(board, cfg, capsys):
    conn, _ = board
    tid = _placed_block(conn, "work", "needs host: ci-b", host="ci-a")
    assert blocks.reroute_placement_blocks(conn, cfg) == ([(tid, "ci-b")], [])
    undo, = re.findall("`hermes (kanban attr rm [^`]*)`", kb.list_comments(conn, tid)[-1].body)
    import argparse
    parser = argparse.ArgumentParser()
    kanban_parser.build_parser(parser.add_subparsers())
    assert kanban.kanban_command(parser.parse_args(undo.split())) == 0
    assert need(conn, tid).host is None


@pytest.mark.parametrize("source,taken_out", [("reroute", True), ("flag", False)])
def test_a_generated_reason_can_be_undone_on_a_bare_studio_pin(studio_card, source, taken_out):
    """Prism df5f61c849fa: the undo gives back the pin as it stood; a reason somebody gave still holds its pin."""
    conn, tid = studio_card
    attrs.set_attr(conn, tid, "requires", "studio-state", source=source)
    if taken_out:
        kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    else:
        with pytest.raises(ValueError, match="Studio-served reason"):
            kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    assert need(conn, tid).host == "studio" and need(conn, tid).hard == (() if taken_out else ("studio-state",))


def test_a_reroutes_reason_a_flag_pin_leans_on_stays(board, monkeypatch):
    """Prism fc51e46e7253: the pin came after the reason, so taking that out gives back nothing that ever stood."""
    conn, _ = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state"})
    tid = card(conn, "work")
    attrs.set_attr(conn, tid, "requires", "studio-state", source="reroute")
    kb.card_records("attr", ["set", tid, "host", "studio"])
    with pytest.raises(ValueError, match="Studio-served reason"):
        kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    assert need(conn, tid).host == "studio" and need(conn, tid).hard == ("studio-state",)
    kb.card_records("attr", ["rm", tid, "host", "studio"])
    kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    assert need(conn, tid).host is None and need(conn, tid).hard == ()


@pytest.mark.parametrize("source", ["reroute", "body"])
def test_a_line_that_has_no_row_is_no_reason_for_the_pin(board, monkeypatch, source):
    """Prism 30d9fe7855b6: dispatch reads the rows, and drops a Studio pin whose reason only the text still gives."""
    conn, _ = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state"})
    tid = card(conn, "work" if source == "reroute" else "requires: studio-state\nwork")
    if source == "reroute":
        attrs.set_attr(conn, tid, "requires", "studio-state", source="reroute")
    kb.card_records("attr", ["set", tid, "host", "studio"])
    kb.edit_task(conn, tid, body="requires: studio-state\nother work")
    with pytest.raises(ValueError, match="Studio-served reason"):
        kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    assert need(conn, tid).host == "studio" and need(conn, tid).hard == ("studio-state",)


def test_a_reroutes_own_pin_and_reason_come_out_in_either_order(board, monkeypatch):
    conn, _ = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state"})
    tid = card(conn, "work")
    kb.card_records("attr", ["set", tid, "host", "ci-a"])
    for pair in (("host", "studio"), ("requires", "studio-state")):
        attrs.set_attr(conn, tid, *pair, source="reroute")
    kb.card_records("attr", ["rm", tid, "requires", "studio-state"])
    kb.card_records("attr", ["rm", tid, "host", "studio"])
    assert need(conn, tid).host == "ci-a" and need(conn, tid).hard == ()


def test_a_reroute_that_changed_no_row_names_no_undo(board, cfg, monkeypatch):
    conn, _ = board
    tid = _placed_block(conn, "work", "needs host: ci-b", host="ci-a")
    attrs.set_attr(conn, tid, "host", "ci-b", source="operator")
    monkeypatch.setattr(blocks, "classify", lambda **_: ("reroute", "ci-b"))
    assert blocks.reroute_placement_blocks(conn, cfg) == ([(tid, "ci-b")], [])
    assert "Undo" not in kb.list_comments(conn, tid)[-1].body

    monkeypatch.setattr(hosts, "remote_workspace_has_content", lambda raw: False)
    tid = card(conn, "requires: docker\nwork")
    kb.claim_task(conn, tid, claimer="alpha")
    assert failfast.reroute_or_park(conn, tid, kb.get_task(conn, tid).current_run_id,
                                    failfast.absent_line("docker", "ci-a"), placed_host="ci-a") == "rerouted"
    assert "undo" not in kb.list_comments(conn, tid)[-1].body.lower()


# --- 8: an unknown word, on the line or in a row --------------------------------------------------

def test_an_edit_refuses_a_flags_unknown_word_as_it_does_a_lines(board, monkeypatch, capsys):
    conn, modes = board
    monkeypatch.setattr(words, "enabled", lambda: True)
    monkeypatch.setattr(words, "_load", lambda _: SimpleNamespace(valid=True, capabilities=["docker"]))
    flagged, plain = card(conn, "work"), card(conn, "work")
    attrs.set_attr(conn, flagged, "requires", "typo", source="flag")
    said = []
    for tid, body in ((flagged, "other work"), (plain, "requires: typo\nother work")):
        assert edit(tid, body) == 2
        said.append(capsys.readouterr().err)
        assert "other work" not in text(conn, tid)
    assert said[0] == said[1] and "typo" in said[0]
    assert edit(plain, "requires: docker\nother work") == 0   # judged by the rows the edit leaves, not those there are
    assert edit(flagged, "other work", "--requires-unknown-ok", "new word") == 0
    assert conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=?", (flagged, words.OVERRIDE_EVENT)).fetchone()
    modes["placement"] = "shadow"
    assert edit(flagged, "yet other work") == 0
    modes["placement"] = "on"
    capsys.readouterr()

    def unreadable(*_):
        raise records.RecordsUnreadable("task_attrs")
    monkeypatch.setattr(records, "placement_edit_view", unreadable)
    assert edit(plain, "work") == 2 and "attrs_unreadable" in capsys.readouterr().err


# --- 10: records.attrs on, off and on again -------------------------------------------------------

@pytest.mark.parametrize("closed_by", ["edit", "backfill"])
@pytest.mark.parametrize("way", ["reopen", "edit"])
def test_a_line_restored_while_attrs_was_off_gets_its_row(board, closed_by, way):
    """Prism 5f8299595c1a: only a removal by hand outlives an edit, never a row the code closed."""
    conn, modes = board
    tid = card(conn, "host: ci-a\nwork")
    if closed_by == "backfill":
        modes.update(attrs="off", placement="off")
    kb.edit_task(conn, tid, body="work")
    modes.update(attrs="shadow", placement="on")
    backfill.reconcile(conn, apply=True)
    assert need(conn, tid).host is None
    modes.update(attrs="off", placement="off")
    kb.edit_task(conn, tid, body="host: ci-a\nwork")
    modes.update(attrs="shadow", placement="on")
    if way == "reopen":
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    else:
        kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-a"


def test_a_flag_a_later_flag_replaced_was_not_removed_by_hand(board):
    conn, _ = board
    tid = card(conn, "host: ci-a\nwork")
    for host in ("ci-a", "ci-b"):
        kb.card_records("attr", ["set", tid, "host", host])
    kb.card_records("attr", ["rm", tid, "host", "ci-b"])
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-a"


def test_a_removal_by_hand_ends_with_its_line(board):
    conn, modes = board
    tid = card(conn, "host: ci-a\nwork")
    attrs.remove_attr(conn, tid, "host")
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host is None
    kb.edit_task(conn, tid, body="work")
    modes.update(attrs="off", placement="off")
    kb.edit_task(conn, tid, body="host: ci-a\nwork")
    modes.update(attrs="shadow", placement="on")
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-a"
