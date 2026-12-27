"""t_d904a88a: ``history_links``, links to finished cards that are not in Linear, shown as attachments on the live issue.

Real ``linear-sync``, ``claim`` and ``--rebuild`` against the recorded GraphQL fake; synthetic boards, no network. The fake
returns an issue's attachments 50 to a page with a true ``hasNextPage``, as Linear does.
"""
from __future__ import annotations

import contextlib
import sys
import time

import pytest

from agent import redact, secret_served as ss
from hermes_cli import kanban_db as kb, kanban_linear_history as hist, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import ME, NS, PERSON, TEAM, TOO_FAST, RecoveryLinear
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, FAKE_SECRET, _board
from tests.hermes_cli.test_kanban_linear_secret_release import _vault
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
KEY = "        {}: {}\n"
BASE = KEY.format("send", "deferred") + KEY.format("recovery_checkpoint", "true")
ON, OUTCOME = KEY.format("history_links", "true"), KEY.format("history_outcome", "true")
SPLIT = KEY.format("enrollment_profile", "split")
CLOSED = 1_790_000_000
DAY = time.strftime("%Y-%m-%d", time.localtime(CLOSED))
MUTATIONS = ("IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate", "AttachmentDelete")


class HistoryLinear(RecoveryLinear):
    """Pages attachments on every issue read, answers an attachment write with its id, and can refuse one by URL."""

    def __init__(self):
        super().__init__()
        self.atomic = True   # as live: one refused alias undoes its request
        self.refuse, self.refusal = (), "synthetic refused attachment"   # parts of the attachment URLs Linear refuses
        self.keep = False    # refuse to delete an attachment

    def _node(self, issue):
        node = super()._node(issue)
        node["attachments"] = self._attachment_page(node["attachments"]["nodes"], 0)
        return node

    def _AttachmentCreate(self, v):
        inp = v["input"]
        if any(part in inp["url"] for part in self.refuse):
            return {"attachmentCreate": None}, self.refusal
        super()._AttachmentCreate(v)
        row = self.issues[inp["issueId"]]["attachments"][inp["url"]]
        row.update(title=inp["title"], subtitle=inp.get("subtitle"))
        return {"attachmentCreate": {"success": True, "attachment": {"id": row["id"]}}}, None

    def _AttachmentDelete(self, v):
        if self.keep:
            return {"attachmentDelete": None}, "synthetic refused delete"
        for issue in self.issues.values():
            for url, row in list(issue["attachments"].items()):
                if row["id"] == v["id"]:
                    del issue["attachments"][url]
                    return {"attachmentDelete": {"success": True}}, None
        return {"attachmentDelete": None}, "Entity not found: Attachment"


def _setup(tmp_path, monkeypatch, extra=ON):
    fake = HistoryLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=f'{{approved_ref: "{APPROVED}"}}')
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + BASE + extra)
    return fake, conn


def _config(old, new):
    cfg = kb.kanban_home() / "config.yaml"
    assert old in cfg.read_text()
    cfg.write_text(cfg.read_text().replace(old, new))


@contextlib.contextmanager
def _write():
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        yield conn


def _close(conn, card, at=CLOSED, result=None, status="done"):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ?, completed_at = ?, result = ? WHERE id = ?", (status, at, result, card))


def _pair(conn, *, title="Router re-pin red", result=None, kind="derived-from"):
    """A live card that came from a finished one."""
    live = kb.create_task(conn, title="Live work", assignee="lane-a")
    old = kb.create_task(conn, title=title)
    kb.link_tasks(conn, old, live, kind=kind)
    _close(conn, old, result=result)
    return live, old


def _issue(fake, card):
    return next(i for i in fake.issues.values() if any(u.endswith(f"/{card}") and u.startswith(lt.URL_ROOT)
                                                      for u in i["attachments"]))


def _history(fake, card):
    return [a for a in _issue(fake, card)["attachments"].values() if "kanban_history" in a["metadata"]]


def _sync(exit_code=0, checkpoint=True):
    step = cli("linear-sync")
    assert step["exit"] == exit_code, step
    assert ("checkpoint: confirmed" in step["stdout"]) is checkpoint, step
    return step["stdout"]


def _writes(fake, start):
    return [op for op, _ in fake.requests[start:] if op in MUTATIONS]


def _rows():
    with contextlib.closing(kb.connect()) as conn:
        return {tuple(r[:2]): tuple(r[2:]) for r in conn.execute(f"SELECT * FROM {hist.TABLE}")}


# --- 1. off ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("extra", ["", KEY.format("history_links", "false"), OUTCOME])
def test_off_asks_and_writes_nothing(tmp_path, monkeypatch, all_assignees_spawnable, extra):
    fake, conn = _setup(tmp_path, monkeypatch, extra)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    out = _sync()
    assert "history:" not in out and old not in fake.sent_text() and _history(fake, live) == []
    assert set(fake.http) <= {"Viewer", "Issues", "ReadBatch", "WriteBatch"}
    with contextlib.closing(kb.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (hist.TABLE,)).fetchone()


# --- 2, 3. one attachment, and what changes it --------------------------------------------------------------------------
def test_one_attachment_then_nothing_more(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn, result="not to be sent")
    dry = cli("linear-sync", "--dry-run")
    assert "history: would send=1 delete=0" in dry["stdout"] and not fake.issues, dry
    assert "history: sent=1 deleted=0 refused=0\n" in _sync()
    (shown,) = _history(fake, live)
    assert (shown["url"], shown["title"], shown["subtitle"], shown["metadata"]) == (
        f"https://kanban.ace/t/{old}", "Came from: Router re-pin red", f"done {DAY}", {"kanban_history": 1})
    assert _rows()[(live, old)][0] == shown["id"] and "not to be sent" not in fake.sent_text()
    for _ in range(2):
        start = len(fake.requests)
        assert "history:" not in _sync()
        assert [op for op, _ in fake.requests[start:]] == ["Issues"]


def test_relations_and_an_odd_id(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, source = _pair(conn)
        gated, merged, led = (kb.create_task(conn, title=t) for t in ("Gated", "Merged", "Led"))
        for child, kind in ((gated, "blocks"), (merged, "after-merge"), (led, "derived-from")):
            kb.link_tasks(conn, live, child, kind=kind)
            _close(conn, child, status="archived", at=None)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('old card/7', 'Odd', 'done', 1)")
            conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES ('old card/7', ?, 'derived-from')", (live,))
    _sync()
    got = {a["title"]: (a["url"], a["subtitle"]) for a in _history(fake, live)}
    assert got == {"Came from: Router re-pin red": (f"https://kanban.ace/t/{source}", f"done {DAY}"),
                   "Blocked: Gated": (f"https://kanban.ace/t/{gated}", "archived"),
                   "Blocked: Merged": (f"https://kanban.ace/t/{merged}", "archived"),
                   "Led to: Led": (f"https://kanban.ace/t/{led}", "archived"),
                   "Came from: Odd": ("https://kanban.ace/kanban?task=old%20card%2F7", "done")}


def test_a_changed_title_updates_and_a_removed_link_deletes(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    (before,) = _history(fake, live)
    with _write() as conn:
        conn.execute("UPDATE tasks SET title = 'Router re-pin green' WHERE id = ?", (old,))
    assert "history: sent=1 deleted=0" in _sync()
    (after,) = _history(fake, live)
    assert (after["id"], after["title"]) == (before["id"], "Came from: Router re-pin green")
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, old, live)
    assert "history: sent=0 deleted=1" in _sync()
    assert _history(fake, live) == [] and _rows() == {}


def test_a_reopened_card_gets_its_real_link_and_loses_the_attachment(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    with _write() as conn:   # back in scope, but its own text holds it: the real link cannot go yet
        conn.execute("UPDATE tasks SET status = 'todo', title = ? WHERE id = ?", (f"now {FAKE_SECRET}", old))
    assert "history:" not in _sync(3, checkpoint=False)
    assert len(_history(fake, live)) == 1
    with _write() as conn:
        conn.execute("UPDATE tasks SET title = 'Router again' WHERE id = ?", (old,))
    assert "history: sent=0 deleted=1" in _sync()
    record = _issue(fake, live)["attachments"][f"{lt.URL_ROOT}{NS}/{live}"]["metadata"]
    assert f"{old}>{live}" in record["links"] and _history(fake, live) == []


def test_another_base_moves_the_attachments(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    _config(ON, ON + KEY.format("history_base", "http://10.0.0.5:9119/x/"))
    assert "history: sent=1 deleted=1" in _sync()
    assert [a["url"] for a in _history(fake, live)] == [f"http://10.0.0.5:9119/x/kanban?task={old}"]


@pytest.mark.parametrize("old,new", [(ON, KEY.format("history_links", "1")), (ON, ON + KEY.format("history_outcome", "'on'")),
                                     (ON, ON + KEY.format("history_base", "kanban.ace")),
                                     (ON, ON + KEY.format("history_base", "https://kanban.invalid/hermes"))])
def test_a_wrong_setting_is_one_line_and_holds_nothing(tmp_path, monkeypatch, all_assignees_spawnable, old, new):
    fake, conn = _setup(tmp_path, monkeypatch, new)
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    out = _sync()
    assert out.count("history:") == 1 and "must be" in out and _history(fake, live) == []


# --- 4. room -------------------------------------------------------------------------------------------------------------
def test_27_links_show_seven_and_one_for_all(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live = kb.create_task(conn, title="Live work")
        ids = [kb.create_task(conn, title=f"Old {n:02d}") for n in range(27)]
        for n, card in enumerate(ids):
            if n in (3, 4):   # old, but links that gate come first
                kb.link_tasks(conn, live, card, kind=("blocks", "after-merge")[n - 3])
            else:
                kb.link_tasks(conn, card, live, kind="derived-from")
            _close(conn, card, at=CLOSED + n)
    assert "history: sent=8 " in _sync()
    shown = _history(fake, live)
    assert [a["title"] for a in shown] == ["Blocked: Old 04", "Blocked: Old 03",
                                           *(f"Came from: Old {n}" for n in range(26, 21, -1)), "All links of this card"]
    assert (shown[-1]["url"], shown[-1]["subtitle"]) == (f"https://kanban.ace/t/{live}", "27 finished cards")
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, ids[26], live)
    assert "history: sent=2 deleted=1" in _sync()   # the next newest moves up, and the count changes
    assert len(_history(fake, live)) == 8 and _history(fake, live)[-1]["title"] == "Came from: Old 21"


def test_one_that_waits_for_its_real_link_keeps_its_place(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
        ids = [kb.create_task(conn, title=f"Old {n}") for n in range(8)]
        for card in ids:
            _close(conn, card)
        for card in ids[:7]:
            kb.link_tasks(conn, card, live, kind="derived-from")
    assert "history: sent=8 " in _sync()
    with _write() as conn:   # reopened, and held by its own text
        conn.execute("UPDATE tasks SET status = 'todo', title = ? WHERE id = ?", (f"now {FAKE_SECRET}", old))
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'derived-from')", (ids[7], live))
    assert "history:" not in _sync(3, checkpoint=False)
    assert len(_history(fake, live)) == 8
    with _write() as conn:
        conn.execute("UPDATE tasks SET title = 'Router again' WHERE id = ?", (old,))
    _sync()
    _sync()
    assert {a["url"].rpartition("/")[2] for a in _history(fake, live)} == set(ids)


@pytest.mark.parametrize("there,added", [(45, 0), (43, 2)])
def test_an_almost_full_issue(tmp_path, monkeypatch, all_assignees_spawnable, there, added):
    fake, conn = _setup(tmp_path, monkeypatch, "")
    with contextlib.closing(conn):
        live, _ = _pair(conn)
        for n in range(3):
            card = kb.create_task(conn, title=f"Old {n}")
            kb.link_tasks(conn, card, live, kind="derived-from")
            _close(conn, card)
    _sync()
    at = _issue(fake, live)["attachments"]
    for n in range(there - len(at)):
        at[f"https://example.com/{n}"] = {"id": f"p{n}", "url": f"https://example.com/{n}", "metadata": {},
                                         "creator": {"id": PERSON}}
    _config(BASE, BASE + ON)
    _sync()
    assert len(_history(fake, live)) == added and len(at) == 45
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, live, "lane-a", "still going out")
    _sync()
    assert [c["body"] for c in fake.comments.values()] == ["still going out"] and len(at) == 45


# --- 5. egress -----------------------------------------------------------------------------------------------------------
def test_a_secret_never_leaves(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, ON + OUTCOME)
    late = "y" * 490 + " " + FAKE_SECRET   # the cut at 500 would leave a piece no pattern matches
    with contextlib.closing(conn):
        live, a = _pair(conn, title=f"Rotate {FAKE_SECRET}", result=f"token {FAKE_SECRET}")
        b, c = (kb.create_task(conn, title=t) for t in ("Clean title", "Long result"))
        for card, result in ((b, late), (c, "z" * 900)):
            kb.link_tasks(conn, card, live, kind="derived-from")
            _close(conn, card, result=result)
    out = _sync()
    sent = fake.sent_text()
    assert "ghp_" not in sent and FAKE_SECRET[:9] not in sent and "ghp_" not in out
    got = {s["url"].rpartition("/")[2]: s for s in _history(fake, live)}
    assert got[a]["title"] == f"Came from: finished card {a}" and "messages" not in got[a]["metadata"]
    assert got[b]["title"] == "Came from: Clean title" and "messages" not in got[b]["metadata"]
    assert got[c]["metadata"] == {
        "kanban_history": 1, "title": "Came from: Long result", "messages": [{"body": "z" * 500}],
        "attributes": [{"name": "Card", "value": c}, {"name": "Status", "value": "done"}, {"name": "Closed", "value": DAY}]}


@pytest.mark.parametrize("where", ["live", "finished"])
def test_a_value_masked_on_either_card_is_in_no_title_or_result(tmp_path, monkeypatch, all_assignees_spawnable, where):
    masks = KEY.format("withheld_texts", "true") + KEY.format("masked_texts", "true")
    fake, conn = _setup(tmp_path, monkeypatch, ON + OUTCOME + masks)
    value = "Zq8vTn3kLw5xRb7p"
    with contextlib.closing(conn):
        live, old = _pair(conn, title=f"Old {value}", result=f"it was {value}")
        other, last = _pair(conn, title="Clean title", result=f"it was {value}")   # neither card hides it: as before
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (f"Fix it.\nDB_PASSWORD={value}", live if where == "live" else old))
            if where == "finished":   # masked while it was open, before the board was enrolled again
                conn.execute("UPDATE tasks SET status = 'todo', title = 'Fix it', result = NULL WHERE id = ?", (old,))
    if where == "finished":
        _sync()
        assert cli("linear-unenrol")["exit"] == 0
        with contextlib.closing(kb.connect()) as conn:
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET title = ? WHERE id = ?", (f"Old {value}", old))
            _close(conn, old, result=f"it was {value}")
    cli("linear-sync")
    (shown,), (clean,) = _history(fake, live), _history(fake, other)
    assert shown["title"] == f"Came from: finished card {old}" and "messages" not in shown["metadata"]
    assert value not in str(shown)
    assert clean["title"] == "Came from: Clean title" and clean["metadata"]["messages"] == [{"body": f"it was {value}"}]


def test_unreadable_secret_stores_rewrite_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    _sync()
    before = _history(fake, live)
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: None)
    out = cli("linear-sync")["stdout"]
    assert out.count("history:") == 1 and "secret_store_unreadable" in out
    assert _history(fake, live) == before


def test_a_secret_stored_during_the_run_is_known_to_its_next_chunk(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, ON + OUTCOME)
    (kb.kanban_home() / "config" / "secret-classes.json").write_text('{"never_print_names": {"password": "password"}}')
    monkeypatch.setattr(redact, "known_needles", ss.known_needles)   # the real stores, not conftest's
    monkeypatch.setattr(ss, "_STORES_FILES_S", 0.0)
    value = "Quiet9Harbor7Lantern"   # no pattern matches it: only the store says that it is one
    with contextlib.closing(conn):
        pairs = [_pair(conn, title=f"Old {value}", result=f"it was {value}") for _ in range(2)]
    monkeypatch.setattr(hist, "WRITES", 1)   # one card per chunk
    real = fake._AttachmentCreate

    def stored_after_the_first(v):
        if "kanban_history" in v["input"]["metadata"] and not any(_history(fake, live) for live, _ in pairs):
            _vault(value)
        return real(v)
    monkeypatch.setattr(fake, "_AttachmentCreate", stored_after_the_first)
    assert "history: sent=2 " in _sync()
    first, second = sorted(pairs)
    assert _history(fake, first[0])[0]["title"] == f"Came from: Old {value}"
    assert _history(fake, second[0])[0]["title"] == f"Came from: finished card {second[1]}"
    assert "messages" not in _history(fake, second[0])[0]["metadata"]


def test_a_status_no_card_may_leave_with_is_not_named(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, ON + OUTCOME)
    with contextlib.closing(conn):
        live, old = _pair(conn)
        _close(conn, old, status="cancelled")
    assert "history: sent=1 " in _sync()
    (shown,) = _history(fake, live)
    assert shown["subtitle"] == f"finished {DAY}" and "cancelled" not in fake.sent_text()


# --- a person's edit after this run's poll -----------------------------------------------------------------------------
def _edit_after_poll(monkeypatch, fake, card, **fields):
    """The person's edit lands when everything but the history step is done."""
    real = hist.report

    def report(*args, **kwargs):
        fake.person_edit(_issue(fake, card)["id"], **fields)
        monkeypatch.setattr(hist, "report", real)
        return real(*args, **kwargs)
    monkeypatch.setattr(hist, "report", report)


@pytest.mark.parametrize("profile", ["", SPLIT])
@pytest.mark.parametrize("field,column", [("title", "title"), ("description", "body")])
def test_a_persons_text_edit_is_imported_and_not_hidden(tmp_path, monkeypatch, all_assignees_spawnable, field, column, profile):
    fake, conn = _setup(tmp_path, monkeypatch, ON + profile)
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    _edit_after_poll(monkeypatch, fake, live, **{field: "A person wrote this"})
    assert "history:" not in _sync() and _history(fake, live) == []
    assert "history: sent=1 " in _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert getattr(kb.get_task(conn, live), column).endswith("A person wrote this")   # a body keeps its origin line
    assert len(_history(fake, live)) == 1
    cold(tmp_path, monkeypatch)
    matched()


@pytest.mark.parametrize("fields", [{"priority": 1}, {"state": "state-done"}])
def test_an_issue_a_person_moved_is_left_for_the_next_poll(tmp_path, monkeypatch, all_assignees_spawnable, fields):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    with contextlib.closing(kb.connect()) as conn:   # a delete makes us the newest editor as well
        assert kb.unlink_tasks(conn, old, live)
    _edit_after_poll(monkeypatch, fake, live, **fields)
    start = len(fake.requests)
    assert "history:" not in _sync()
    assert _writes(fake, start) == [] and len(_history(fake, live)) == 1


def test_a_card_taken_in_from_linear_keeps_its_state_and_shows_links(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, ON + KEY.format("intake_creators", f'["{PERSON}"]')
                        + KEY.format("intake_scope", "dedicated-team"))
    with contextlib.closing(conn):
        old = kb.create_task(conn, title="Router re-pin red")
        _close(conn, old)
    iid = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    fake.issues[iid] = {"id": iid, "title": "A person's issue", "description": "with text", "priority": 2, "team": TEAM,
                        "state": "state-todo", "creator": PERSON, "attachments": {}, "history": [], "updatedAt": fake._now()}
    assert "intake: created" in _sync()
    with contextlib.closing(kb.connect()) as conn:
        (live,) = [r[0] for r in conn.execute("SELECT id FROM tasks WHERE id != ?", (old,))]
        kb.link_tasks(conn, old, live, kind="derived-from")
    assert "history: sent=1 deleted=0 refused=0\n" in _sync()
    assert (fake.issues[iid]["state"], fake.issues[iid]["priority"]) == ("state-todo", 2) and len(_history(fake, live)) == 1


# --- 6. the rest of the board does not notice ------------------------------------------------------------------------------
@pytest.mark.parametrize("profile", ["", SPLIT])
def test_claim_checkpoint_and_cold_rebuild(tmp_path, monkeypatch, all_assignees_spawnable, profile):
    fake, conn = _setup(tmp_path, monkeypatch, ON + OUTCOME + profile)
    with contextlib.closing(conn):
        live, _ = _pair(conn, result="merged")
        for n in range(9):
            card = kb.create_task(conn, title=f"Old {n}")
            kb.link_tasks(conn, card, live, kind="derived-from")
            _close(conn, card)
        kb.add_comment(conn, live, "lane-a", "first note")
    _sync()
    assert len(_history(fake, live)) == 8
    claimed = cli("claim", live)
    assert claimed["exit"] == 0, claimed
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, live).status == "running"
        kb.add_comment(conn, live, "lane-a", "second note")
    _sync()
    assert len(fake.comments) == 2 and len(_history(fake, live)) == 8
    cold(tmp_path, monkeypatch)
    assert "staged=1 comments=2" in matched()["stdout"]


def test_unenrol_keeps_what_is_shown_and_a_new_enrolment_cleans_up(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, old, live)
    assert "history: sent=0 deleted=1" in _sync()
    assert _history(fake, live) == []


# --- 7. refused, lost, and not ours ------------------------------------------------------------------------------------------
def test_a_refused_attachment_is_named_and_holds_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
        others = []
        for n in range(4):
            others.append(kb.create_task(conn, title=f"Old {n}"))
            kb.link_tasks(conn, others[-1], live, kind="derived-from")
            _close(conn, others[-1])
    fake.refuse = (old,)
    out = _sync()
    assert "history: sent=4 deleted=0 refused=1\n" in out and out.count("history:") == 1
    assert len(_history(fake, live)) == 4   # the refused one undid a request; the others went again without it
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, live) == lo.CONFIRMED and lo.linear_gate(conn).claim_refusal(conn, live) is None
    start = len(fake.requests)
    assert "history:" not in _sync()   # refused for what it is: the same content is not tried again
    assert [op for op, _ in fake.requests[start:]] == ["Issues"]
    fake.refuse = ()
    with _write() as conn:
        conn.execute("UPDATE tasks SET title = 'Another title' WHERE id = ?", (old,))
    assert "history: sent=1 deleted=0 refused=0\n" in _sync()
    assert len(_history(fake, live)) == 5


def test_a_rate_limit_is_not_remembered_as_a_refusal(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    fake.refuse, fake.refusal = ("/t/",), TOO_FAST
    assert "history: sent=0 deleted=0 refused=0; stopped: rate limited\n" in _sync()
    fake.refuse = ()
    assert "history: sent=1 deleted=0 refused=0\n" in _sync()
    assert len(_history(fake, live)) == 1


def test_history_leaves_the_quota_that_claims_need(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, "")
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    _sync()
    _config(BASE, BASE + ON)
    fake.drain(505)   # the sync's own reserve is a tenth of 5000
    start = len(fake.requests)
    assert "stopped: linear_quota_paced: until" in _sync()
    assert [op for op, _ in fake.requests[start:]] == ["Issues"] and _history(fake, live) == []


def test_a_refused_delete_is_tried_once(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    fake.keep = True
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, old, live)
    assert "history: sent=0 deleted=0 refused=1\n" in _sync()
    start = len(fake.requests)
    assert "history:" not in _sync() and [op for op, _ in fake.requests[start:]] == ["Issues"]


def test_a_new_address_waits_until_the_old_link_is_gone(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    fake.keep = True
    _config(ON, ON + KEY.format("history_base", "http://10.0.0.5:9119"))
    assert "history: sent=0 deleted=0 refused=1\n" in _sync()
    start = len(fake.requests)
    assert "history:" not in _sync() and [op for op, _ in fake.requests[start:]] == ["Issues"]
    assert [a["url"] for a in _history(fake, live)] == [f"https://kanban.ace/t/{old}"]
    fake.keep = False
    with _write() as conn:
        conn.execute("UPDATE tasks SET title = 'Another title' WHERE id = ?", (old,))
    assert "history: sent=1 deleted=1 refused=0\n" in _sync()
    assert [a["url"] for a in _history(fake, live)] == [f"http://10.0.0.5:9119/kanban?task={old}"]


def test_a_run_gives_up_after_three_refusals(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, _ = _pair(conn)
        for n in range(6):
            card = kb.create_task(conn, title=f"Old {n}")
            kb.link_tasks(conn, card, live, kind="derived-from")
            _close(conn, card)
    fake.refuse = ("/t/",)
    out = _sync()
    assert "refused=3; stopped: too many refused writes\n" in out
    assert fake.http.count("WriteBatch") < 12
    _sync()
    assert "history: sent=0 deleted=0 refused=1\n" in _sync()   # 3, 3 and the last one: each run gets further
    assert "history:" not in _sync()


@pytest.mark.parametrize("applied", [True, False])
def test_a_lost_reply_leaves_no_orphan(tmp_path, monkeypatch, all_assignees_spawnable, applied):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    real = fake._AttachmentCreate

    def lost(v):
        if "kanban_history" not in v["input"]["metadata"]:
            return real(v)
        if applied:
            real(v)
        raise TimeoutError("synthetic lost reply")
    monkeypatch.setattr(fake, "_AttachmentCreate", lost)
    out = _sync()
    assert out.count("history:") == 1 and "stopped: WriteBatch: no reply" in out
    assert len(_history(fake, live)) == applied and _rows() == {(live, old): ("", f"https://kanban.ace/t/{old}", "")}
    monkeypatch.setattr(fake, "_AttachmentCreate", real)
    with contextlib.closing(kb.connect()) as conn:   # the link goes before the attachment's id was ever known
        assert kb.unlink_tasks(conn, old, live)
    _sync()
    assert _history(fake, live) == [] and _rows() == {}


def test_a_lost_reply_is_found_after_the_base_changed(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    with _write() as conn:   # as after a send whose reply was lost
        conn.execute(f"UPDATE {hist.TABLE} SET attachment_id = '', content_hash = ''")
    _config(ON, ON + KEY.format("history_base", "http://10.0.0.5:9119"))
    assert "history: sent=1 deleted=1" in _sync()
    assert [a["url"] for a in _history(fake, live)] == [f"http://10.0.0.5:9119/kanban?task={old}"]


def test_only_the_address_we_sent_is_ever_deleted(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        live, old = _pair(conn)
    fake.refuse = (old,)
    assert "refused=1" in _sync()
    url = f"https://other.example/t/{old}"   # the sync's own Linear user linked another site's page of that name
    at = _issue(fake, live)["attachments"]
    at[url] = {"id": "other", "url": url, "metadata": {}, "creator": {"id": ME}}
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, old, live)
    assert "history:" not in _sync()
    assert url in at and _rows() == {}


def test_a_persons_own_link_to_that_card_is_left_alone(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, "")
    with contextlib.closing(conn):
        live, old = _pair(conn)
    _sync()
    url = f"https://kanban.ace/t/{old}"
    theirs = {"id": "theirs", "url": url, "title": "see this", "metadata": {}, "creator": {"id": PERSON}}
    at = _issue(fake, live)["attachments"]
    at[url] = dict(theirs)
    _config(BASE, BASE + ON)
    start = len(fake.requests)
    _sync()
    _sync()
    assert at[url] == theirs and _writes(fake, start) == []
    assert [op for op, _ in fake.requests[start:]].count("ReadBatch") == 1
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, old, live)
    _sync()
    assert at[url] == theirs and _rows() == {}


def test_a_held_card_waits(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, "")
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    _sync()
    fake.person_edit(_issue(fake, live)["id"], description="a person's text")
    with _write() as conn:
        conn.execute("UPDATE tasks SET body = 'a different text' WHERE id = ?", (live,))
    _config(BASE, BASE + ON)
    assert "history:" not in _sync(3, checkpoint=False)
    assert _history(fake, live) == []


def test_writes_name_only_issues_of_the_team(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, conn = _setup(tmp_path, monkeypatch, "")
    with contextlib.closing(conn):
        live, _ = _pair(conn)
    _sync()
    _issue(fake, live)["team"] = "team-elsewhere"
    _config(BASE, BASE + ON)
    start = len(fake.requests)
    _sync()
    assert _writes(fake, start) == [] and _history(fake, live) == []
