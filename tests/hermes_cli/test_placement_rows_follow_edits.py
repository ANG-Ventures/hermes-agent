"""Placement rows stay level with the card's text, and the way back to the text loses nothing (t_37b5a355)."""
import json

import pytest

from hermes_cli import kanban_attr_backfill as backfill, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_db_dispatch as dispatch, kanban_pause_hold as pause, kanban_worker_pool as pool
from tests.hermes_cli import test_dispatch_from_rows as rows, test_kanban_access_bound as access
from tests.hermes_cli import test_kanban_studio_capability_only as only, test_kanban_studio_default_deny as deny
from tests.hermes_cli.test_dispatch_from_rows import _plan, card, tick

board, home = rows.board, rows.home


def need(conn, tid):
    return attrs.requirements(conn, tid)


def to_body(capsys, *flags):
    capsys.readouterr()
    backfill.main(["--to-body", "--db", str(kb.kanban_db_path()), *flags])
    return capsys.readouterr().out


def text(conn, tid):
    return kb.get_task(conn, tid).body


def diffs(conn, tid):
    return conn.execute("SELECT count(*) FROM task_events WHERE kind='placement_diff' AND task_id=?", (tid,)).fetchone()[0]


# --- 1: a body edit -----------------------------------------------------------------------------

def test_edit_keeps_a_row_removed_by_hand(board):
    conn, _ = board
    tid = card(conn, "host: ci-a")
    attrs.remove_attr(conn, tid, "host")
    kb.edit_task(conn, tid, body="host: ci-a\nUpdated instructions")
    assert need(conn, tid).host is None
    kb.edit_task(conn, tid, body="host: ci-b")
    assert need(conn, tid).host == "ci-b"


@pytest.mark.parametrize("source", ["reroute", "inherited"])
def test_edit_outranks_an_older_row(board, source):
    conn, _ = board
    tid = card(conn, "host: ci-b\nrequires: docker\nwork")
    attrs.set_attr(conn, tid, "host", "ci-b", source=source)
    attrs.set_attr(conn, tid, "requires", "docker", source=source)
    kb.edit_task(conn, tid, body="work, no pin")
    assert need(conn, tid).host is None and need(conn, tid).hard == ()
    attrs.set_attr(conn, tid, "host", "ci-b", source=source)
    kb.edit_task(conn, tid, body="host: ci-a\nwork")
    assert need(conn, tid).host == "ci-a"


@pytest.mark.parametrize("source", ["reroute", "inherited"])
def test_removing_a_generated_line_in_shadow_retires_its_row(board, source):
    """Prism 13ae83d2ea18 on 2265: the line and its row were written together, and deleting the line is the undo."""
    conn, modes = board
    modes["placement"] = "shadow"
    tid = card(conn, "host: ci-b\nrequires: docker (re-routed after BROWSER on ci-a)\nwork")
    for pair in (("host", "ci-b"), ("requires", "docker"), ("requires", "screen")):
        attrs.set_attr(conn, tid, *pair, source=source)
    kb.edit_task(conn, tid, body="host: ci-b\nwork")
    assert need(conn, tid).host == "ci-b" and need(conn, tid).hard == ("screen",)   # row-only: no line was deleted
    kb.edit_task(conn, tid, body="work")
    assert need(conn, tid).host is None and need(conn, tid).hard == ("screen",)


@pytest.mark.parametrize("source", ["operator", "flag"])
@pytest.mark.parametrize("declared", ["host: ci-a\nrequires: docker\nwork", "work"])
def test_edit_never_retires_an_operator_or_flag_row(board, source, declared):
    conn, _ = board
    tid = card(conn, declared)
    attrs.set_attr(conn, tid, "host", "ci-a", source=source)
    attrs.set_attr(conn, tid, "requires", "docker", source=source)
    for body in ("work", "host: ci-b\nwork"):
        kb.edit_task(conn, tid, body=body)
        assert need(conn, tid).host == "ci-a" and need(conn, tid).hard == ("docker",)


def test_a_declared_word_hardens_a_soft_flag(board):
    conn, _ = board
    tid = card(conn, "work")
    attrs.set_attr(conn, tid, "requires", "docker", source="flag", strength="soft")
    kb.edit_task(conn, tid, body="other work")
    assert need(conn, tid).soft == ("docker",)
    kb.edit_task(conn, tid, body="requires: docker\nwork")
    assert need(conn, tid).hard == ("docker",) and need(conn, tid).soft == ()


def test_prose_edit_keeps_a_reroute(board):
    conn, _ = board
    tid = card(conn, "host: ci-a\nwork")
    attrs.set_attr(conn, tid, "host", "ci-b", source="reroute")
    attrs.set_attr(conn, tid, "requires", "docker", source="inherited")
    kb.edit_task(conn, tid, body="host: ci-a\nother work")
    assert need(conn, tid).host == "ci-b" and need(conn, tid).hard == ("docker",)


def test_specify_and_dashboard_are_edits_too(board):
    from plugins.kanban.dashboard import plugin_api as api
    conn, _ = board
    tid = kb.create_task(conn, title="x", assignee="alpha", body="host: ci-a", triage=True)
    attrs.remove_attr(conn, tid, "host")
    assert kb.specify_triage_task(conn, tid, body="host: ci-a\nspecified")
    assert need(conn, tid).host is None
    api._patch_title_body(conn, tid, api.UpdateTaskBody(body="host: ci-a\nfrom the page"), None)
    assert need(conn, tid).host is None


def test_edit_writes_no_row_when_switched_off(board):
    conn, modes = board
    modes.update(attrs="off", placement="off")
    tid = card(conn, "host: ci-a")
    before = conn.total_changes
    statements = []
    conn.set_trace_callback(statements.append)
    kb.edit_task(conn, tid, body="host: ci-b")
    conn.set_trace_callback(None)
    assert conn.total_changes > before and not [q for q in statements if "task_attrs" in q or "SELECT body" in q]


# --- 2: a card that comes back -------------------------------------------------------------------

@pytest.mark.parametrize("way", ["reopen", "descendant", "dashboard"])
def test_card_back_from_done_gets_its_rows(board, way):
    from hermes_cli import kanban_status_move as move
    conn, modes = board
    modes.update(attrs="off", placement="off")
    parent = card(conn, "parent")
    tid = kb.create_task(conn, title="x", assignee="alpha", body="host: ci-a", parents=[parent])
    conn.execute("UPDATE tasks SET status='done'")
    modes.update(attrs="shadow", placement="on")
    backfill.reconcile(conn, apply=True)
    assert need(conn, tid).host is None
    if way == "reopen":
        assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    elif way == "descendant":
        kb.invalidate_descendants_for_parent_reopen(conn, parent, author="operator")
    else:
        assert move._set_status_direct(conn, tid, "todo")
    assert need(conn, tid).host == "ci-a"


def test_reopen_keeps_a_row_removed_by_hand(board):
    conn, _ = board
    tid = card(conn, "host: ci-a")
    attrs.remove_attr(conn, tid, "host")
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    assert need(conn, tid).host is None


# --- 3: the claim's pause hold -------------------------------------------------------------------

@pytest.fixture
def paused(monkeypatch):
    monkeypatch.setattr(pause, "_decide_manifest", lambda *args: None)
    monkeypatch.setattr(pause, "_fwa_hold", lambda host, cache: ("wait", f"pause_hold ({host}:test)"))
    monkeypatch.setattr(pause, "follows_origin", lambda: False)
    monkeypatch.setattr(pause, "soft_release_on", lambda: False)
    monkeypatch.setattr(pause, "_pin_words", lambda cache: (("ci-a", "ci-b"), {}))
    monkeypatch.setattr(pause, "_host_names", lambda host, cache: {host})


@pytest.mark.parametrize("body,row,claimed", [("host: ci-a", "ci-b", True), ("host: ci-b", "ci-a", False)])
def test_claim_reads_the_pin_the_dispatcher_read(board, paused, body, row, claimed):
    conn, modes = board
    tid = card(conn, body)
    conn.execute("UPDATE tasks SET origin_host='ci-a' WHERE id=?", (tid,))
    attrs.set_attr(conn, tid, "host", row, source="reroute")
    modes["placement"] = "off"
    with pytest.raises(pause.PauseHeld) if claimed else pytest.MonkeyPatch.context():
        pause.refuse_if_held(conn, tid)
    modes["placement"] = "on"
    if claimed:
        assert kb.claim_task(conn, tid) is not None
    else:
        with pytest.raises(pause.PauseHeld):
            kb.claim_task(conn, tid)


def test_claim_waits_on_unreadable_rows(board, paused):
    conn, _ = board
    tid = card(conn, "host: ci-b")
    conn.execute("UPDATE tasks SET origin_host='ci-a' WHERE id=?", (tid,))
    conn.execute("ALTER TABLE task_attrs RENAME TO gone")
    with pytest.raises(pause.PauseHeld, match="attrs_unreadable"):
        kb.claim_task(conn, tid)


def test_claim_of_a_card_with_no_origin_waits_on_unreadable_rows(board, paused):
    """Prism ed036c8ebce9: the dispatcher holds this card too."""
    conn, modes = board
    tid = card(conn, "work")
    conn.execute("UPDATE tasks SET origin_host=NULL WHERE id=?", (tid,))
    conn.execute("ALTER TABLE task_attrs RENAME TO gone")
    with pytest.raises(pause.PauseHeld, match="attrs_unreadable"):
        kb.claim_task(conn, tid)
    modes["placement"] = "shadow"
    assert kb.claim_task(conn, tid) is not None


# --- 5: the Studio reason an edit generates ------------------------------------------------------

def test_studio_reason_of_an_edit(board, monkeypatch):
    conn, modes = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state"})
    tid = card(conn, "original")
    body = "host: studio\nlaunchctl print gui/501"
    assert kb.edit_task(conn, tid, body=body)
    assert text(conn, tid) == body
    row, = attrs.read_attrs(conn, tid, "requires")
    assert (row.value, row.source, row.reason) == ("studio-state", "reroute", "auto: card names studio_launchd")
    kb.edit_task(conn, tid, body=body + "\nmore")
    assert need(conn, tid).hard == ("studio-state",)
    kb.edit_task(conn, tid, body=body + "\nand more")
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert kb.reopen_task(conn, tid, actor="operator", reason="premature completion") == (True, None)
    assert need(conn, tid).hard == ("studio-state",)
    kb.edit_task(conn, tid, body="somewhere else")
    assert need(conn, tid).hard == () and need(conn, tid).host is None
    modes["placement"] = "shadow"
    kb.edit_task(conn, tid, body=body)
    assert "requires: studio-state (auto: card names studio_launchd)" in text(conn, tid)
    assert need(conn, tid).hard == ("studio-state",)
    # Switched on with the line still in the text, then edited without it: the word must not get lost.
    modes["placement"] = "on"
    kb.edit_task(conn, tid, body=body)
    assert text(conn, tid) == body and need(conn, tid).hard == ("studio-state",)


STUDIO_WORK = "host: studio\nlaunchctl print gui/501"


@pytest.fixture
def studio_card(board, monkeypatch):
    conn, _ = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state", "vault-write"})
    tid = card(conn, "original")
    kb.edit_task(conn, tid, body=STUDIO_WORK)
    assert need(conn, tid).hard == ("studio-state",)
    return conn, tid


def test_a_heading_above_the_pin_keeps_the_generated_reason(studio_card):
    """Prism 8112ded36ae9: the entry check reads only a pin on the first line; the router reads every line."""
    conn, tid = studio_card
    kb.edit_task(conn, tid, body="# Instructions\n" + STUDIO_WORK)
    assert need(conn, tid).host == "studio" and need(conn, tid).hard == ("studio-state",)
    kb.edit_task(conn, tid, body="# Instructions\nno pin")
    assert need(conn, tid).host is None and need(conn, tid).hard == ()


def test_work_that_needs_no_studio_retires_the_generated_reason(studio_card):
    conn, tid = studio_card
    kb.edit_task(conn, tid, body="host: studio\nplain work")
    assert need(conn, tid).hard == ()


def test_generated_reason_removed_by_hand_stays_removed(studio_card):
    """Prism 00a86c780f46: until the pin or the reason itself changes."""
    conn, tid = studio_card
    attrs.remove_attr(conn, tid, "requires", "studio-state")
    for body in (STUDIO_WORK, STUDIO_WORK + "\nmore prose"):
        kb.edit_task(conn, tid, body=body)
        assert need(conn, tid).hard == ()
    kb.edit_task(conn, tid, body=STUDIO_WORK + "\nskill_view")
    assert need(conn, tid).hard == ("studio-state",)


@pytest.mark.parametrize("between", ["somewhere else", "host: studio\nplain work",
                                     "requires: vault-write\n" + STUDIO_WORK, STUDIO_WORK + "\nrequires: vault-write"])
def test_an_edit_can_bring_the_generated_reason_back(studio_card, between):
    conn, tid = studio_card
    kb.edit_task(conn, tid, body=between)
    kb.edit_task(conn, tid, body=STUDIO_WORK)
    assert need(conn, tid).hard == ("studio-state",)


@pytest.mark.parametrize("source", ["operator", "flag"])
def test_a_generated_reason_never_replaces_a_persons_soft_word(board, monkeypatch, source):
    """Prism 46327d2057dd."""
    conn, _ = board
    monkeypatch.setattr("hermes_cli.kanban_studio_capability.create_reasons", lambda _: {"studio-state"})
    tid = card(conn, "work")
    attrs.set_attr(conn, tid, "requires", "studio-state", source=source, strength="soft", reason="prefer")
    for body in (STUDIO_WORK, "plain work"):
        kb.edit_task(conn, tid, body=body)
        row, = attrs.read_attrs(conn, tid, "requires")
        assert (row.source, row.strength, row.reason) == (source, "soft", "prefer")


BROWSER = "requires: browser-session\n"


@pytest.mark.parametrize("old,row,new,refused", [
    (BROWSER, ("ci-a", "reroute"), "host: studio\n" + BROWSER, True),
    (BROWSER, ("ci-a", "operator"), "host: studio\n" + BROWSER, False),
    ("host: ci-a\n" + BROWSER, ("ci-a", "reroute"), BROWSER, False),
    ("host: studio\n" + BROWSER, None, "host: studio\n" + BROWSER + "more prose", False),
])
def test_the_edit_check_reads_the_pin_the_edit_saves(board, monkeypatch, old, row, new, refused):
    """Prism e511820856fa. Last case: the pin's row was removed by hand, and the edit does not bring it back."""
    from hermes_cli import kanban_studio_browser_pin as guard
    conn, _ = board
    monkeypatch.setattr(guard, "enabled", lambda: True)
    tid = card(conn, old)
    attrs.remove_attr(conn, tid, "host")
    if row:
        attrs.set_attr(conn, tid, "host", row[0], source=row[1])
    said = guard.edit_refusal(attrs.read_attrs(conn, tid), new, text(conn, tid), attrs.removed_by_hand(conn, tid))
    kb.edit_task(conn, tid, body=new)
    assert (need(conn, tid).host == "studio") == refused == bool(said)


# --- 4, 6, 7, 8, 9: the way back to the text -----------------------------------------------------

def test_rollback_keeps_ignored_lines_and_the_header(board, capsys):
    conn, _ = board
    body = "origin: discord (1) x\nintro\nhost: ci-a\nreach: legal\nrequires:\nkeep me\n"
    tid = card(conn, body)
    stored = text(conn, tid)
    attrs.set_attr(conn, tid, "host", "ci-b", source="reroute")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    assert text(conn, tid) == stored.replace("ci-a", "ci-b")


def test_rollback_puts_a_new_line_under_the_header(board, capsys):
    conn, _ = board
    tid = card(conn, "origin: discord (1) x\nwork")
    stored = text(conn, tid)
    attrs.set_attr(conn, tid, "host", "ci-b", source="reroute")
    attrs.set_attr(conn, tid, "requires", "docker", source="inherited")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    header, rest = stored.split("\n", 1)
    assert text(conn, tid) == f"{header}\nhost: ci-b\nrequires: docker\n{rest}"


def test_rollback_keeps_ignored_words_on_a_reach_line(board, capsys, monkeypatch):
    conn, _ = board
    cfg = pool.PoolConfig(hosts=("ci-a", "ci-b"), reach_aliases=("build-gw",))
    monkeypatch.setattr(pool, "read_pool", lambda *a, **kw: cfg)
    tid = card(conn, "reach: legal, build-gw -- ask them\nwork")
    attrs.remove_attr(conn, tid, "reach")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    assert text(conn, tid).endswith("\n\nreach: legal -- ask them\nwork")


@pytest.mark.parametrize("pin", ["any", "ci-b"])
@pytest.mark.parametrize("first", ["host: ci-a\n", "```\nhost: ci-a\n```\n"])
def test_rollback_replaces_only_the_pin_the_parser_reads(board, capsys, pin, first):
    """Prism 5d12946d1f67: the first pin counts, a later host line is the author's text."""
    conn, _ = board
    tid = card(conn, first + "Expected config:\nhost: ci-b\n")
    stored = text(conn, tid)
    attrs.set_attr(conn, tid, "host", pin, source="reroute")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    head, tail = stored.split(first)
    assert text(conn, tid) == f"{head}host: {pin}\n" + first * first.startswith("`") + tail


def test_rollback_never_deletes_a_later_host_line(board, capsys):
    """With the pin gone the later line would become the pin: no text can say that, so none is written."""
    conn, _ = board
    tid = card(conn, "host: ci-a\nExpected config:\nhost: ci-b\n")
    stored = text(conn, tid)
    attrs.remove_attr(conn, tid, "host")
    out = to_body(capsys, "--apply")
    assert "not representable" in out and out.endswith("different=1\n")
    assert text(conn, tid) == stored


def test_rollback_reads_back_the_whole_text(board, capsys, monkeypatch):
    conn, _ = board
    tid = card(conn, "host: ci-a\nkeep me\nhost: ci-b\n")
    stored = text(conn, tid)
    attrs.set_attr(conn, tid, "host", "any", source="reroute")
    rewrite = backfill._rewrite
    for lost in ("keep me\n", "\nhost: ci-b"):
        monkeypatch.setattr(backfill, "_rewrite", lambda body, wanted: rewrite(body, wanted).replace(lost, ""))
        assert "not representable" in to_body(capsys, "--apply") and text(conn, tid) == stored


@pytest.mark.parametrize("declared,row,stays", [
    ("host: ci-a\nrequires: docker", ("requires", "docker"), "host: ci-a"),
    ("requires: screen", ("requires", "docker"), "requires: docker, screen"),
    ("host: ci-a", ("requires", "docker"), "host: ci-a"),
])
def test_rollback_keeps_what_was_never_recorded(board, capsys, declared, row, stays):
    conn, modes = board
    modes.update(attrs="off", placement="off")
    tid = card(conn, declared + "\nnever mirrored")
    modes.update(attrs="shadow", placement="on")
    attrs.set_attr(conn, tid, *row, source="inherited")
    out = to_body(capsys, "--apply")
    assert out.endswith("different=1\n") and "never recorded" in out
    assert stays in text(conn, tid) and "requires: docker" in text(conn, tid) and "never mirrored" in text(conn, tid)


@pytest.mark.parametrize("body", ["work only", "host: example.com\nwork"])
def test_rollback_cannot_say_an_unknown_pin_without_a_registry(board, capsys, monkeypatch, body):
    conn, modes = board
    monkeypatch.setattr(pool, "known_host_ids", lambda *_, **kw: ())
    tid = card(conn, body)
    stored = text(conn, tid)
    attrs.set_attr(conn, tid, "host", "example.com", source="flag")
    assert tick(conn).placement_waits[tid].startswith("pin_unknown_host")
    out = to_body(capsys, "--apply")
    assert "not representable" in out and out.endswith("different=1\n")
    assert text(conn, tid) == stored
    modes["placement"] = "off"
    assert tid not in tick(conn).placement_waits


@pytest.mark.parametrize("old,row,new", [
    ("host: ci-a", None, "work"),
    ("work", None, "host: ci-a\nwork"),
    ("host: ci-b", ("host", "ci-b"), "work"),
    ("host: ci-a", ("host", "ci-b"), "host: any\nwork"),
    ("work", ("requires", "docker"), "requires: screen, docker\nwork"),
])
def test_no_difference_after_an_edit(board, capsys, old, row, new):
    conn, _ = board
    tid = card(conn, old)
    if row:
        attrs.set_attr(conn, tid, *row, source="reroute")
    kb.edit_task(conn, tid, body=new)
    stored = text(conn, tid)
    assert to_body(capsys) == "different=0\n"
    assert to_body(capsys, "--apply") == "different=0\n" and text(conn, tid) == stored


@pytest.mark.parametrize("readable", [True, False])
def test_rollback_of_a_reopened_card_whose_text_was_archived(board, capsys, monkeypatch, readable):
    """Prism 7bbc3d0f50a2: the stub is not the card's text. Rewriting it would cut the link to the original."""
    from hermes_cli import kanban_archive_read as archive
    conn, _ = board
    tid = card(conn, "requires: docker\nthe original")
    full = text(conn, tid)
    stub = f"the orig\n[retention-stub: 900 chars moved to {archive.ARCHIVE_NAME} (ghij); more]"
    conn.execute("UPDATE tasks SET body=? WHERE id=?", (stub, tid))

    def whole_text(conn, task):
        if readable and task.body == stub:
            task.body = full
        return task
    monkeypatch.setattr(archive, "whole_text", whole_text)
    out = to_body(capsys, "--apply")
    assert out.endswith(f"different={int(not readable)}\n")
    assert conn.execute("SELECT body FROM tasks WHERE id=?", (tid,)).fetchone()[0] == (full if readable else stub)


@pytest.mark.parametrize("sep", ["\u2028", "\x0b", "\r"])
def test_rollback_splits_lines_where_the_parser_does(board, capsys, sep):
    """Prism 5d12946d1f67, second form: only a line feed ends a line for the parser."""
    conn, _ = board
    tid = card(conn, f"Instructions{sep}requires: example-only\nrequires: docker\n")
    stored = text(conn, tid)
    attrs.remove_attr(conn, tid, "requires", "docker")
    assert to_body(capsys, "--apply").endswith("different=0\n")
    assert text(conn, tid) == stored.replace("requires: docker", "")


def test_rollback_writes_a_pin_given_by_alias(board, capsys, monkeypatch):
    """Prism f144ed0b7d58."""
    conn, _ = board
    monkeypatch.setattr(pool, "pin_aliases", lambda *_, **kw: {"build-box": "ci-a"})
    tid = card(conn, "Work")
    attrs.set_attr(conn, tid, "host", "build-box", source="operator")
    out = to_body(capsys, "--apply")
    assert "not representable" not in out and out.endswith("different=0\n")
    assert backfill.attrs.board_attrs(text(conn, tid))[-1].value == "ci-a"


# --- 10, 12: what shadow costs and says ----------------------------------------------------------

def test_told_difference_takes_no_write_lock(board):
    conn, modes = board
    modes["placement"] = "shadow"
    tid = card(conn, "host: ci-a")
    attrs.remove_attr(conn, tid, "host")
    dispatch._placement_diff(conn, tid, ["pin", "ci-a"], ["local", None])
    statements = []
    conn.set_trace_callback(statements.append)
    dispatch._placement_diff(conn, tid, ["pin", "ci-a"], ["local", None])
    conn.set_trace_callback(None)
    assert len(statements) == 1 and diffs(conn, tid) == 1


def test_moving_host_lists_are_capped_per_day(board):
    conn, _ = board
    tid = card(conn, "work")
    for n in range(50):
        dispatch._placement_diff(conn, tid, ["portable", [f"ci-{n}"]], ["portable", None])
    assert diffs(conn, tid) == attrs.PLACEMENT_DIFFS_PER_DAY
    conn.execute("UPDATE task_events SET created_at=created_at-90000 WHERE kind='placement_diff'")
    dispatch._placement_diff(conn, tid, ["portable", ["next day"]], ["portable", None])
    assert diffs(conn, tid) == attrs.PLACEMENT_DIFFS_PER_DAY + 1


def test_real_planned_shadow_tick_answers_as_off(board, monkeypatch):
    conn, modes = board
    monkeypatch.setattr(pool.SpilloverPlan, "take", lambda *a, **kw: None)   # spawn_limit bounds local starts only
    same = card(conn, "host: ace-ai")
    moved = card(conn, "host: ace-ai")
    attrs.set_attr(conn, moved, "host", "ace-media", source="reroute")
    freed = card(conn, "host: ace-ai\nwork")
    attrs.remove_attr(conn, freed, "host")

    def answers(mode):
        modes["placement"] = mode
        result = tick(conn, _plan(), dry=False)
        assert not result.spawned
        return result.routes, result.placement_waits, result.unknown_pins

    off = answers("off")
    assert {r["task_id"]: r["host"] for r in off[0]} == dict.fromkeys((same, moved, freed), "ace-ai")
    for _ in range(3):
        assert answers("shadow") == off
    assert [diffs(conn, tid) for tid in (same, moved, freed)] == [0, 1, 1]
    pair = json.loads(json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE kind='placement_diff' AND task_id=?", (moved,)).fetchone()[0])["pair"])
    assert (pair[0][0][1], pair[1][0][1]) == ("ace-ai", "ace-media")


@pytest.mark.parametrize("planned", [True, False])
@pytest.mark.parametrize("body,row,told", [("host: ci-a", "ci-b", 1), ("host: ci-b", "ci-a", 1), ("host: ci-a", "ci-a", 0)])
def test_shadow_asks_the_pause_hold_about_the_rows_pin(board, paused, monkeypatch, planned, body, row, told):
    """Prism db6c98831fa1: the text's pin holds the card and the row's does not, or the other way round."""
    conn, modes = board
    modes["placement"] = "shadow"
    monkeypatch.setattr(pause, "enabled", lambda: True)
    monkeypatch.setattr(pause, "_fwa_hold", lambda host, cache: ("wait", "pause_hold (ci-a:test)") if host == "ci-a" else None)
    monkeypatch.setattr(pool.SpilloverPlan, "take", lambda *a, **kw: None)
    hosts = [rows._host("ci-a"), rows._host("ci-b")]
    cfg = pool.PoolConfig(hosts=("ci-a", "ci-b"), profiles=("alpha",), pool_hosts=tuple(hosts))
    tid = card(conn, body)
    conn.execute("UPDATE tasks SET origin_host='ci-a' WHERE id=?", (tid,))
    attrs.set_attr(conn, tid, "host", row, source="reroute")
    for _ in range(2):
        plan = pool.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg) if planned else None
        waits = tick(conn, plan, dry=False).placement_waits
        assert waits.get(tid, "").startswith("pause_hold") == (body == "host: ci-a")
    assert diffs(conn, tid) == told


# --- from 2265: root over ssh, and the boot check ------------------------------------------------

@pytest.mark.parametrize("body,hosts", [("host: ace-ai\n" + access.NAS, None), (access.NAS, ("ci-box", "ace-media"))])
def test_served_root_over_ssh_routes_the_same_from_rows(board, monkeypatch, body, hosts):
    """Prism 1c76a76cd685: the row view carries no command lines, so the dispatcher must read the card's own."""
    conn, modes = board
    monkeypatch.setattr(dispatch, "_capability_tick", lambda cfg: access._nas_ctx())
    card(conn, body)

    def answer(mode):
        modes["placement"] = mode
        plan = pool.plan([access._host(h, n) for n, h in enumerate(("ace-ai", "ci-box", "ace-media"))], {},
                         probe=lambda h: (1.0, 16), config=access._nas_cfg())
        plan.band, plan.spill_reason = "spilling", "load"
        result = dispatch.dispatch_once(conn, spillover=plan, spawn_limit=4, reconcile_orphans=False, dry_run=True)
        route, = result.routes
        return {k: route[k] for k in ("route", "rule", "host", "outcome", "code")}

    off = answer("off")
    assert answer("on") == off
    assert off["host"] in hosts if hosts else off["outcome"] == "held"


def test_boot_check_reads_rows_through_the_store(board, tmp_path):
    from hermes_cli import kanban_host_capabilities as caps, kanban_placement_failfast as failfast
    from hermes_cli import kanban_records as records, kanban_worker_hosts as hosts
    conn, _ = board
    (tmp_path / caps.MAP_FILE).write_text(json.dumps(access.NAS_MAP))
    (tmp_path / caps.INDEX_FILE).write_text("{}")
    tid = card(conn, "work")
    attrs.set_attr(conn, tid, "requires", "nas-admin", source="operator")
    env = {hosts.PLACEMENT_ENV: json.dumps({"host": "ace-ai"}), caps.CAPS_ENV: json.dumps({"nas-admin": "enforce"})}
    assert failfast.boot_check(tid, env, conn=conn, fleet_dir=tmp_path) == failfast.absent_line("nas-admin", "ace-ai")
    conn.execute("DROP TABLE task_attrs")
    with pytest.raises(records.RecordsAbsent):
        failfast.boot_check(tid, env, conn=conn, fleet_dir=tmp_path)


# --- from 2244: the dispatcher's readers of a card whose text says nothing -----------------------

@pytest.fixture
def studio_rows(board, home, monkeypatch):
    """An empty card whose rows pin it to the Studio for studio-state, under Studio default-deny."""
    conn, _ = board
    monkeypatch.setattr(dispatch, "_capability_tick", lambda cfg: only._caps())
    monkeypatch.setattr(dispatch, "_studio_last_resort", lambda *a: True)

    def make(status="ready", allow=("studio-state", "review_lane")):
        deny._cfg(home, True, list(allow))
        tid = card(conn, "")
        attrs.set_attr(conn, tid, "host", "studio", source="operator")
        attrs.set_attr(conn, tid, "requires", "studio-state", source="operator")
        conn.execute("UPDATE tasks SET body='', status=? WHERE id=?", (status, tid))
        conn.commit()
        return conn, tid
    return make


def admitted(conn, tid):
    raw, = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='allocation' "
                        "ORDER BY id DESC", (tid,)).fetchone()
    return json.loads(raw)["studio_capability"]


@pytest.mark.parametrize("status", ["ready", "review"])
def test_empty_text_with_a_required_row_through_the_tick(studio_rows, status):
    """Prism 96a035aa8f84: the review event names what the gate admitted on, as the ready one does."""
    conn, tid = studio_rows(status)
    _, spawned = deny._tick(conn, spillover=deny._plan(free=2), spawn_limit=4)
    assert [t for t, _ in spawned] == [tid]
    assert admitted(conn, tid)["capability"] == "studio-state"


@pytest.mark.parametrize("status", ["ready", "review"])
def test_empty_text_with_a_required_row_is_held_by_the_tick(studio_rows, status):
    conn, tid = studio_rows(status, allow=())
    result, spawned = deny._tick(conn, spillover=deny._plan(free=2), spawn_limit=4)
    assert not spawned and result.placement_waits[tid].startswith("studio_default_deny:studio-state")


def plain(conn, tid):
    return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def test_held_origin_asks_the_rows_for_the_pin(board, paused, monkeypatch):
    conn, _ = board
    tid = card(conn, "")
    attrs.set_attr(conn, tid, "host", "ci-a", source="operator")
    monkeypatch.setattr(pause, "enabled", lambda: True)
    monkeypatch.setattr(pause, "destination_wait", lambda host, cache: "paused")
    assert dispatch._reroute_off_held_origin(conn, plain(conn, tid), "ci-a", {}) == ("origin", "ci-a")
    assert dispatch._reroute_off_held_origin(conn, plain(conn, tid), "ci-b", {})[0] == "wait"


def test_unreadable_rows_never_read_as_nothing_justified_it(studio_rows, monkeypatch):
    conn, tid = studio_rows()
    monkeypatch.setattr(dispatch, "_route_row_base", lambda *a, **kw: ("local", None))
    conn.execute("ALTER TABLE task_attrs RENAME TO gone")
    assert dispatch._route_row(conn, plain(conn, tid), deny._plan(free=2), caps=only._caps(), studio_on=True,
                               rules_out={tid: "host_studio"}) == ("wait", "attrs_unreadable")


def test_a_ported_card_whose_command_only_the_studio_serves(board):
    from hermes_cli import kanban_worktree_port as port
    conn, _ = board
    tid = card(conn, access.NAS)
    doc = {**access.NAS_MAP, "hosts": {"studio": {"capabilities": ["nas-admin"]}, "ace-ai": {"capabilities": []}}}
    view = dispatch._PlacementRow(plain(conn, tid), need(conn, tid))
    assert port.hard_missing(view, access._nas_ctx(doc, pool=("ace-ai",)), "ace-ai", conn=conn) == ["nas-admin"]
