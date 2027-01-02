"""The operator's board verbs with the board on another computer, one by one (t_511e5022).

The rig is ``test_kanban_coordinator``'s: two kanban homes, and a stand-in for ``ssh`` that runs the far command under
the other one. Here the board lives on ``b`` and every call is typed on ``a``, which holds an old copy.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tests.hermes_cli import test_kanban_coordinator as _rig
from hermes_cli import kanban
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

pytestmark = pytest.mark.platforms("posix")      # a /bin/sh stand-in for ssh
hosts, REMOTE_CMD, _cli = _rig.hosts, _rig.REMOTE_CMD, _rig._cli
PR = "ANG-Ventures/hermes-home#1"


@pytest.fixture
def away(hosts):
    """``(a, b, card)``: the card lives on b, the board's home; this process is on a."""
    a, card = _rig._board_on_b_stale_copy_on_a(hosts)
    b = hosts("b")
    hosts("a")
    return a, b, card


def _on(hosts, home: str, read):
    hosts(home)
    try:
        with kbc.connect_closing(readonly=True) as conn:
            return read(conn)
    finally:
        hosts("a")


def _refused(done, home: str = "b-host") -> str:
    """The refusal: on stderr, nothing run, and where to type the call."""
    assert done.returncode == 1 and "is not sent there" in done.stderr, done
    assert f"On {home} (ssh b): {REMOTE_CMD} kanban " in done.stderr
    return done.stderr


def test_records_keeps_a_pull_request_hold_on_the_boards_home(away, hosts):
    a, b, _card = away
    (b / "config.yaml").write_text("records:\n  holds: 'on'\n")
    done = _cli("records", "hold", "set", PR, "--reason", "wait for the other one")
    assert done.returncode == 0, done.stderr
    held = lambda conn: [tuple(r) for r in conn.execute("SELECT repo, number, reason FROM pr_holds")]
    assert _on(hosts, "b", held) == [("ang-ventures/hermes-home", 1, "wait for the other one")]
    assert "records rebuild" in _refused(_cli("records", "rebuild", "--check"))


def test_admit_is_judged_by_the_boards_home(away):
    """Its own refusals come back: the card is found there, and no card of it starts on a home that is a guest."""
    _a, b, card = away
    missing = _cli("--board", "default", "admit", "t_00000000", "--host", "any", "--reason", "ruling")
    assert missing.returncode == 1 and "REFUSED t_00000000: no such card" in missing.stderr, missing.stderr
    kco.write_pointer(b, kco.Pointer(kco.HERE, epoch=1, origin="the-first-home"))
    guest = _cli("admit", card, "--host", "studio", "--reason", "ruling", "--studio-loop")
    assert guest.returncode == 1 and "not the-first-home" in guest.stderr, guest.stderr


def test_dispatch_is_a_pass_of_the_boards_home(away):
    _a, _b, card = away
    done = _cli("--board", "default", "dispatch", "--dry-run", "--json")
    assert done.returncode == 0, done.stderr
    assert card in done.stdout and "skipped_nonspawnable" in json.loads(done.stdout)


def _session_on_a(a: Path, sid: str) -> None:
    from hermes_state import SessionDB
    db = SessionDB(a / "state.db")
    try:
        db.create_session(session_id=sid, source="discord", origin_json=json.dumps(
            {"platform": "discord", "chat_id": "chat-a", "chat_type": "group", "user_id": "u1", "profile": "default"}))
    finally:
        db.close()


@pytest.mark.parametrize("typed", ["terminal", "chat"])
def test_rehome_knows_the_chat_of_a_session_of_the_callers_computer(away, hosts, typed):
    a, b, card = away
    _session_on_a(a, "sess-a")
    call = ["rehome", card, "--session", "sess-a"]
    said = _cli(*call).stdout if typed == "terminal" else kco.run_slash(" ".join(call))
    assert f"Re-homed {card} to session sess-a (discord:chat-a)" in said, said
    assert _on(hosts, "b", lambda conn: (kb.get_task(conn, card).session_id, [
        (s["platform"], s["chat_id"], s["user_id"]) for s in kbn.list_notify_subs(conn, card)])) == (
        "sess-a", [("discord", "chat-a", "u1")])
    unknown = _cli("rehome", card, "--session", "sess-nobody-has")
    assert unknown.returncode == 1 and "has no chat to route to (unknown-session)" in unknown.stderr


def test_a_chat_of_the_callers_computer_keeps_its_cards_over_a_new_session(away, hosts):
    """Its conversation goes along with a rehome, and closeout matches cards by the setting of the board's home."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    from hermes_cli import conversations
    a, b, card = away
    (b / "config.yaml").write_text("records:\n  card_homes: 'on'\n")       # the old home has no such switch
    chat = SessionSource(platform=Platform.DISCORD, chat_id="chat-a", chat_type="group", user_id="u1")
    key = "agent:main:discord:group:chat-a"
    _session_on_a(a, "sess-a")
    cid = conversations.upsert(chat, profile="default", session_key=key, session_id="sess-a")
    done = _cli("rehome", card, "--session", "sess-a")
    assert done.returncode == 0, done.stderr
    assert _on(hosts, "b", lambda conn: tuple(conn.execute(
        "SELECT session_id, home_conversation_id FROM tasks WHERE id=?", (card,)).fetchone())) == ("sess-a", cid)
    _session_on_a(a, "sess-a2")
    assert conversations.upsert(chat, profile="default", session_key=key, session_id="sess-a2") == cid
    closeout = _cli("session-closeout", "sess-a2", "--no-network", "--json")
    assert closeout.returncode == 0 and json.loads(closeout.stdout)["cards_listed"] == [card], closeout
    # a session that no chat has run does not hide the cards of one that did
    from hermes_cli.kanban_session_closeout import board_rows
    (cards, unreadable), (_by, total, _per) = board_rows(a, ["sess-a2", "sess-of-no-chat"])
    assert ([c["id"] for c in cards], unreadable, total) == ([card], [], 1)


def test_a_rehome_typed_in_one_chat_names_another(away, hosts, monkeypatch):
    from gateway.config import Platform
    from gateway.session import SessionSource
    from hermes_cli import conversations
    a, b, card = away
    (b / "config.yaml").write_text("records:\n  card_homes: 'on'\n")
    cids = {}
    for name in ("red", "blue"):
        _session_on_a(a, f"sess-{name}")
        cids[name] = conversations.upsert(
            SessionSource(platform=Platform.DISCORD, chat_id=f"chat-{name}", chat_type="group", user_id="u1"),
            profile="default", session_key=f"agent:main:discord:group:chat-{name}", session_id=f"sess-{name}")
    assert _cli("rehome", card, "--session", "sess-red").returncode == 0      # its own chat hands it on
    monkeypatch.setenv("HERMES_SESSION_ID", "sess-red")
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:discord:group:chat-red")
    said = kco.run_slash(f"rehome {card} --session sess-blue")
    assert "Re-homed" in said, said
    assert _on(hosts, "b", lambda conn: conn.execute(
        "SELECT home_conversation_id FROM tasks WHERE id=?", (card,)).fetchone()[0]) == cids["blue"]


def test_the_chat_that_calls_goes_before_the_chat_that_was_sent(monkeypatch):
    from gateway import kanban_home_route
    monkeypatch.setattr(kanban_home_route, "forwarded_rows", {"sess-a": {"row": None, "chat": "chat-sent"}})
    monkeypatch.setattr(kbn, "forwarded_chats", {"sess-a": ("chat-calling",)})
    assert kbn._conversation_of("sess-a", create=False, calling=True) == "chat-calling"
    assert kbn._conversation_of("sess-a", create=False, calling=False) == "chat-sent"


@pytest.mark.parametrize("here", ["other sessions", "no session store"])
@pytest.mark.parametrize("verb", ["rehome", "edit"])
def test_a_session_only_the_boards_home_has_is_found_there(away, hosts, verb, here):
    a, b, card = away
    if here == "other sessions":
        _session_on_a(a, "sess-other")
    _session_on_a(b, "sess-b")
    done = _cli(verb, card, "--session", "sess-b")
    assert done.returncode == 0, done.stderr
    assert _on(hosts, "b", lambda conn: (kb.get_task(conn, card).session_id, [
        s["chat_id"] for s in kbn.list_notify_subs(conn, card)])) == ("sess-b", ["chat-a"])


def test_rehome_says_when_the_callers_sessions_cannot_be_read(away, hosts):
    a, _b, card = away
    (a / "state.db").write_bytes(b"not a database, and long enough to be read as one" * 40)
    done = _cli("rehome", card, "--session", "sess-a")
    assert done.returncode == 1 and "state.db lookup for sess-a failed" in done.stderr, done.stderr
    assert _on(hosts, "b", lambda conn: kb.get_task(conn, card).session_id) is None


@pytest.mark.parametrize("typed", ["terminal", "chat"])
def test_session_closeout_reads_the_cards_there_and_writes_its_report_here(away, hosts, tmp_path, typed):
    a, b, card = away
    _session_on_a(a, "sess-a")
    assert _cli("rehome", card, "--session", "sess-a").returncode == 0
    hosts("a")
    out = tmp_path / "report" / "closeout.md"
    call = ["session-closeout", "sess-a", "--no-network", "--out", str(out)]
    said = _cli(*call).stdout if typed == "terminal" else kco.run_slash(" ".join(call))
    assert f"wrote {out} (1 cards" in said, said
    text = out.read_text(encoding="utf-8")
    assert card in text and "lives on b" in text and "only in the stale copy" not in text
    as_json = json.loads(_cli("session-closeout", "sess-a", "--no-network", "--json").stdout)
    assert as_json["cards_listed"] == [card] and as_json["by_status"] == {"ready": 1}
    assert [s["id"] for s in as_json["cost"]["sessions"]] == ["sess-a"]        # this computer's session store
    kco.write_pointer(a, kco.Pointer(kco.MOVING, "b-host", "b", REMOTE_CMD, 2, since=2**40))
    moving = _cli("session-closeout", "sess-a", "--no-network")
    assert moving.returncode == 1 and "is moving to b-host" in moving.stderr and not moving.stdout


def test_a_review_claim_is_made_there_without_a_workspace(away, hosts, monkeypatch):
    _a, b, card = away
    monkeypatch.setenv("HERMES_SESSION_ID", "20270102_000000_reviewer")
    elsewhere = "/proc/no-such-directory/can/be/made"          # the card was worked on another computer
    hosts("b")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET status='review', session_id='20270102_000000_reviewer', workspace_kind='dir', workspace_path=? WHERE id=?",
                     (elsewhere, card))
        conn.commit()
    hosts("a")
    done = _cli("claim", card, "--review")
    assert done.returncode == 0 and f"Claimed {card}\nWorkspace: {elsewhere}\n" in done.stdout, done
    assert _on(hosts, "b", lambda conn: kb.get_task(conn, card).status) == "running"
    # the same session may use it: the claim carries the caller's session, not one of the board's home
    back = _cli("request-changes", card, "--body", "fix it", "--finding", "one", "--lens", "all=done",
                "--json", json.dumps({"head_sha": "n/a: no PR"}))
    assert back.returncode == 0, back.stderr


def test_a_claim_to_work_a_card_is_typed_where_its_workspace_is_made(away, hosts):
    _a, _b, card = away
    assert "workspace directory" in _refused(_cli("claim", card))
    assert _on(hosts, "b", lambda conn: kb.get_task(conn, card).status) == "ready"


def test_boards_are_listed_and_made_there_but_no_path_goes_along(away, tmp_path):
    a, b, _card = away
    assert _cli("boards", "create", "team").returncode == 0
    listed = {row["slug"]: row for row in json.loads(_cli("boards", "list", "--json").stdout)}
    assert set(listed) == {"default", "team"} and listed["default"]["db_path"].startswith(str(b))
    assert (b / "kanban" / "boards" / "team").is_dir() and not (a / "kanban" / "boards" / "team").exists()
    assert _cli("boards", "rm", "team").returncode == 0
    for call in (["export", "default", "-o", str(tmp_path / "x.tgz")], ["import", str(tmp_path / "x.tgz")],
                 ["create", "other", "--default-workdir", str(tmp_path)],
                 ["set-default-workdir", "default", str(tmp_path)]):
        assert f"`kanban boards {call[0]}`" in _refused(_cli("boards", *call))


def test_resource_rows_are_the_boards_but_local_is_this_computer(away, hosts):
    _a, b, card = away
    (b / "fleet").mkdir(exist_ok=True)
    (b / "fleet" / "kanban-reach-matrix.json").write_text(json.dumps({"hosts": {"gpu-one": {}}}))
    hosts("b")
    with kbc.connect_closing() as conn:
        kb.claim_task(conn, card)
    hosts("a")
    add = ["resource", "add", card, "--kind", "container", "--id", "rig", "--host"]
    assert "fleet host name" in _refused(_cli(*add, "local"))
    done = _cli(*add, "gpu-one")
    assert done.returncode == 0, done.stderr
    check = _cli("resource", "check", card)
    assert check.returncode == 1 and "RESOURCES=open outstanding=1" in check.stdout
    assert _cli("resource", "mark", card, "--kind", "container", "--id", "rig", "--host", "gpu-one", "--state", "stopped",
                "--reason", "by hand").returncode == 0
    assert "RESOURCES=ok" in _cli("resource", "check", card).stdout


def test_linear_sync_is_refused_with_the_place_to_type_it(away):
    assert "kanban linear-sync ..." in _refused(_cli("--board", "default", "linear-sync"))
    assert "kanban claim ..." in kco.run_slash("claim t_00000000")      # a chat is told the same of a form


def test_nothing_changes_while_the_board_is_here(hosts, monkeypatch):
    """No pointer: no verb asks another computer, whatever list it is on."""
    hosts("a")
    monkeypatch.setattr(kco, "_send", lambda *_a, **_kw: pytest.fail("asked another computer"))
    with kbc.connect_closing() as conn:
        card = kb.create_task(conn, title="here", assignee="alpha")
    for rest in ("--board default dispatch --dry-run", "boards list", f"resource check {card}", f"claim {card}",
                 "session-closeout nobody --no-network", f"rehome {card} --session nobody"):
        assert "is not sent there" not in kanban.run_slash(rest) and kco.away() is None
        kco.run_slash(rest)


def test_a_copy_of_the_board_is_made_whole_here(away, tmp_path):
    """The Studio's backup runs it on copies it took from the board's home: two files here, no board."""
    copy = tmp_path / "default.kanban.db"
    with sqlite3.connect(copy) as conn:
        conn.execute("CREATE TABLE tasks(id TEXT)")
    done = _cli("--board", "default", "comment-archive", "whole", str(copy), "--archive", str(tmp_path / "kanban-archive.db"))
    assert done.returncode == 0 and json.loads(done.stdout) == {"copy": str(copy), "cards": 0}, done.stderr
    assert "kanban comment-archive ..." in _refused(_cli("--board", "default", "comment-archive", "run"))
