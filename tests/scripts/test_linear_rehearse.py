"""``scripts/linear_rehearse.py`` on two synthetic boards: the report, and that no card text and no request leaves.

The script runs as its operator runs it: a child process over a throwaway home, its network calls refused.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli.linear_fake import MeteredLinear

pytestmark = pytest.mark.platforms("posix")   # the board sync lock is fcntl
REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "linear_rehearse.py"
MARK = "zebrafinch"                                       # in every text: none of it may be printed
FAKE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"   # a made-up token shape the redactor knows
CONFIG = """kanban:
  backend:
    boards:
      default: linear
      side-board: linear
  linear:
    boards:
      default:
        namespace: rehearsal-default
        team_id: team-one
        workspace_id: space-one
        recovery_checkpoint: true
        enrollment_profile: compact
        send: deferred
        real_text: {approved_ref: "12345678901234567"}
      side-board:
        namespace: rehearsal-side
        team_id: team-one
        workspace_id: space-one
        recovery_checkpoint: true
        real_text: {approved_ref: "12345678901234567"}
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "copies"
    (home / "secrets" / "op-cache").mkdir(parents=True)
    (home / "config").mkdir()
    (home / "config" / "secret-classes.json").write_text("{}", encoding="utf-8")
    (home / "config.yaml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    kb.create_board("side-board")
    return home


def _run(home, *argv, **launch):
    """The script in a shell whose own home is not the copy, unless ``launch`` says so."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | {
        "PYTHONDONTWRITEBYTECODE": "1", "HERMES_HOME": str(home.parent / "operator")} | launch
    return subprocess.run([sys.executable, str(SCRIPT), str(home), "--json", str(home.parent / "report.json"), *argv],
                          cwd=home.parent, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=240)


def _rehearse(home, *argv, **launch):
    done, report = _run(home, *argv, **launch), home.parent / "report.json"
    return done, json.loads(report.read_text(encoding="utf-8")) if report.exists() else None


def _enrolled(db):
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_checkpoint_local'").fetchone())


def _clean_board(board, *, comments=30):
    """A parent and a child that both go, with a withheld link from closed history."""
    with contextlib.closing(kb.connect(board=board)) as conn:
        parent = kb.create_task(conn, title=f"{MARK} parent", body=f"## {MARK}\nSee https://example.com/a_b [draft]")
        child = kb.create_task(conn, title=f"{MARK} child", body="origin: discord (1) session s_x\n\nplain")
        closed = kb.create_task(conn, title=f"{MARK} closed")
        kb.link_tasks(conn, parent, child)
        kb.link_tasks(conn, closed, child, kind="derived-from")
        for n in range(comments):
            kb.add_comment(conn, child, "lane-a", f"{MARK} note {n}\r\n+ kept as is")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (closed,))
    return parent, child


def test_report_of_a_clean_board_and_one_with_refused_texts(home):
    with contextlib.closing(kb.connect()) as conn:
        def card(title, **kw):
            return kb.create_task(conn, title=f"{MARK} {title}", **kw)
        good, closed = card("good"), card("closed")
        big = card("big", body=MARK + "x" * 62_616)                    # over the compact profile's body cap
        behind = kb.add_comment(conn, big, "lane-a", f"{MARK} waits for its card")
        both = card("t" * 200, body=f"{MARK} key {FAKE_SECRET}")       # title over the cap AND a pattern match
        child = card("child")
        key = kb.add_comment(conn, good, "lane-a", f"{MARK} token {FAKE_SECRET}")
        kb.add_comment(conn, good, "lane-a", f"{MARK} fine")
        kb.link_tasks(conn, closed, good, kind="derived-from")         # history: withheld
        kb.link_tasks(conn, big, child)                                # a refused card gates one that goes
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (closed,))
    _clean_board("side-board")

    done, report = _rehearse(home)
    assert done.returncode == 1, done.stdout + done.stderr
    assert MARK not in done.stdout + done.stderr + json.dumps(report) and FAKE_SECRET[:12] not in done.stdout
    assert report["network_attempts"] == {} and report["provider"]["over_cap"] == report["provider"]["over_quota"] == 0
    main, side = report["boards"]

    assert side["board"] == "side-board" and all(side["checks"].values()), done.stdout
    assert side["sent"] == side["local"] == {"card": 2, "comment": 30, "link": 1}
    assert side["withheld"] == {"derived-from": 1} and side["excluded"] == 1 and side["refused"] == []
    assert side["checkpoint"] == "clean" and side["cold"]["staged"] == 2 and side["claims_refused"] == {}

    assert main["board"] == "default" and main["withheld"] == {"derived-from": 1}
    assert main["refused"] == sorted([
        [big, "body", "egress:field_unapproved"], [both, "body", "egress:secret_pattern"],
        [both, "title", "egress:field_unapproved"], [good, f"comment:{key}", "egress:secret_pattern"]])
    assert main["refusal_codes"] == {"egress:field_unapproved": 2, "egress:secret_pattern": 2}
    assert main["waiting"] == {"comment": 1} and behind != key
    assert main["sent"] == {"card": 2, "comment": 1, "link": 1} and main["local"] == {"card": 4, "comment": 3, "link": 1}
    # What a refused text does: the rest is sent exactly, but nothing can be rebuilt from Linear. The checkpoint never
    # turns clean, and without it the refused parent of a sent card is a missing endpoint for the whole board.
    assert main["checks"] == {"readback exact": True, "cold rebuild matched-to-checkpoint": False,
                              "CLI show == worker show, every card": False}
    assert main["checkpoint"] == "pending" and "checkpoint is pending" in main["cold"]["refusal"]
    assert "missing endpoint" in main["cold_no_checkpoint"]["refusal"] and main["cold_no_checkpoint"]["staged"] == 0
    assert len(main["shows"]["absent"]) == 4 and main["claims_refused"] == {"linear_parent_pending": 1, "linear_pending": 3}
    assert "EFFECT of 4 refused text(s): the rest of the board synced" in done.stdout


@pytest.mark.parametrize("rewritten", [True, False])
def test_one_refused_comment_stops_the_checkpoint_of_the_whole_board(home, rewritten):
    parent, child = _clean_board("side-board", comments=2)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        kb.add_comment(conn, child, "lane-a", MARK + "x" * 20_000)     # over the comment cap
        if not rewritten:
            kb.edit_task(conn, parent, body=f"{MARK} with nothing Linear rewrites")
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert done.returncode == 1 and board["checkpoint"] == "pending" and board["cold"]["exit"] == 3, done.stdout
    assert board["sent"] == {"card": 2, "comment": 2, "link": 1} and board["checks"]["readback exact"]
    cold, shows = board["cold_no_checkpoint"], board["shows"]
    if rewritten:   # no checkpoint to say that the rewritten description is ours: the rebuild refuses the board
        assert cold["staged"] == 0 and "source text missing or differs" in cold["refusal"], done.stdout
        assert shows["absent"] == sorted([parent, child])
    else:           # both readers agree, and both show the card without the text Linear never got
        assert cold["staged"] == 2 and shows["absent"] == shows["cli_worker_differ"] == [], done.stdout
        assert shows["source_differ"] == [child]


def test_refuses_an_enrolled_copy_and_a_linked_file(home):
    _clean_board("side-board", comments=1)
    assert _rehearse(home, "--board", "side-board")[0].returncode == 0
    again, _ = _rehearse(home, "--board", "side-board")
    assert again.returncode == 2 and "was enrolled before" in again.stderr
    os.link(home / "kanban.db", home.parent / "live.db")
    linked, _ = _rehearse(home, "--board", "default")
    assert linked.returncode == 2 and "rehearse on a copy" in linked.stderr


def test_refuses_a_board_file_that_links_out_of_the_home(home):
    outside = home.parent / "custom-live"
    outside.mkdir()
    (home / "kanban.db").rename(outside / "kanban.db")
    (home / "kanban.db").symlink_to(outside / "kanban.db")
    done, report = _rehearse(home, "--board", "default")
    assert done.returncode == 2 and "rehearse on a copy" in done.stderr and report is None, done.stdout + done.stderr
    assert not _enrolled(outside / "kanban.db")


@pytest.mark.parametrize("link", [os.symlink, os.link])
@pytest.mark.parametrize("beside", [".", "kanban/boards/side-board"])   # every verb opens the default board too
def test_refuses_a_linked_file_beside_a_board(home, beside, link):
    live, lock = home.parent / "live.db", home / beside / "kanban.db.init.lock"
    live.write_bytes(b"a live board")
    lock.unlink(missing_ok=True)
    link(live, lock)
    done, report = _rehearse(home, "--board", "side-board")
    assert live.read_bytes() == b"a live board"
    assert done.returncode == 2 and "kanban.db.init.lock is linked" in done.stderr and report is None, done.stderr


def test_refuses_another_spelling_of_a_live_home(home, monkeypatch):
    """A case-insensitive volume, emulated: both spellings name one directory, and ``resolve()`` keeps the caller's."""
    spec = importlib.util.spec_from_file_location("linear_rehearse", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(kb, "_path_identity", lambda path, memo=None: str(path).casefold())
    with pytest.raises(script.Refused, match="live Hermes home"):
        script.boards_of(home.with_name("COPIES"), ["side-board"], [home])


@pytest.mark.parametrize("var, below", [
    ("HERMES_HOME", "."), ("HERMES_HOME", "profiles/coder"), ("HERMES_KANBAN_HOME", "."),
    ("HERMES_KANBAN_DB", "kanban.db"), ("HERMES_KANBAN_DB", "kanban/boards/side-board/kanban.db")])
def test_refuses_the_home_its_own_shell_uses(home, var, below):
    done, report = _rehearse(home, "--board", "side-board", **{var: str(home / below)})
    assert done.returncode == 2 and "live Hermes home" in done.stderr and report is None, done.stdout + done.stderr
    assert not _enrolled(kb.kanban_db_path("side-board"))


@pytest.mark.parametrize("linked", [True, False])
def test_the_report_replaces_no_file(home, linked):
    live, report = home.parent / "live.db", home.parent / "report.json"
    live.write_bytes(b"a live board")
    if linked:
        report.symlink_to(live)
    else:
        live.rename(report)
    done = _run(home, "--board", "side-board")
    assert report.read_bytes() == b"a live board"
    assert done.returncode == 2 and "report.json" in done.stderr, done.stdout + done.stderr
    assert not _enrolled(kb.kanban_db_path("side-board"))


def test_two_teams_may_share_a_namespace(home):
    (home / "config.yaml").write_text(CONFIG.replace("rehearsal-side", "rehearsal-default").replace(
        "team_id: team-one", "team_id: team-two", 1), encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        kb.create_task(conn, title=f"{MARK} alone")
    _clean_board("side-board", comments=1)
    done, report = _rehearse(home)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [board["sent"]["card"] for board in report["boards"]] == [1, 2]


def test_a_rejected_request_is_in_both_logs():
    fake = MeteredLinear()
    body = json.dumps({"operationName": "Viewer", "query": "", "variables": {}}).encode()
    fake.request_cap = len(body) - 1
    assert fake.post("", body, {}, 1)[0] == 413
    fake.hourly = 1
    assert fake.post("", body, {}, 1)[0] == 400
    assert fake.http == ["Viewer"] * 2 and len(fake.sizes) == 2


def test_no_connection_lookup_or_child_process_is_possible():
    probe = """
import importlib.util, socket, subprocess, sys, urllib.request
spec = importlib.util.spec_from_file_location("linear_rehearse", sys.argv[1])
script = importlib.util.module_from_spec(spec)
sys.modules["linear_rehearse"] = script
spec.loader.exec_module(script)
tried = script.deny_network()
for call in (lambda: socket.create_connection(("127.0.0.1", 9)), lambda: socket.socket().connect_ex(("127.0.0.1", 9)),
             lambda: socket.getnameinfo(("127.0.0.1", 9), 0), lambda: urllib.request.urlopen("http://127.0.0.1:9"),
             lambda: subprocess.run(["true"])):
    try:
        call()
    except (PermissionError, urllib.error.URLError) as exc:
        assert "refused" in str(exc) and "linear_rehearse" in str(exc), exc
    else:
        raise SystemExit("not refused")
print(sum(tried.values()))
"""
    done = subprocess.run([sys.executable, "-c", probe, str(SCRIPT)], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0 and int(done.stdout) >= 5, done.stdout + done.stderr
