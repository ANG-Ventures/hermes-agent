"""``scripts/linear_rehearse.py`` on two synthetic boards: the report, and that no card text and no request leaves.

The script runs as its operator runs it: a child process over a throwaway home, its network calls refused.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_quota as lq
from hermes_cli import kanban_linear_secret_release as sr, kanban_linear_transport as lt
from tests.hermes_cli import linear_fake
from tests.hermes_cli.linear_fake import MeteredLinear
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")   # the board sync lock is fcntl
REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "linear_rehearse.py"
MARK = "zebrafinch"                                       # in every text: none of it may be printed
FAKE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"   # a made-up token shape the redactor knows
# The script with another request quota at the fake: how many an hour, how many are left when it starts, and with which
# request the rest of it is gone (operation:number).
LOW_QUOTA = """
import json, runpy, sys
_, repo, hourly, left, last, *sys.argv = sys.argv
sys.path.insert(0, repo)
from tests.hermes_cli.linear_fake import MeteredLinear
start = MeteredLinear.__init__
def low(self):
    start(self)
    self.drain(int(left))
MeteredLinear.hourly, MeteredLinear.__init__ = int(hourly), low
answer, asked = MeteredLinear._answer, []
def cut(self, url, body, headers, timeout):
    asked.append(json.loads(body)["operationName"])
    if f"{asked[-1]}:{asked.count(asked[-1])}" == last:
        self.drain(0)
    return answer(self, url, body, headers, timeout)
MeteredLinear._answer = cut
runpy.run_path(sys.argv[0], run_name="__main__")
"""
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
        withheld_texts: true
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


def _run(home, *argv, quota=(), **launch):
    """The script in a shell whose own home is not the copy, unless ``launch`` says so. ``quota``: of :data:`LOW_QUOTA`."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | {
        "PYTHONDONTWRITEBYTECODE": "1", "HERMES_HOME": str(home.parent / "operator")} | launch
    start = ["-c", LOW_QUOTA, str(REPO), *map(str, (*quota, "")[:3])] if quota else []
    return subprocess.run([sys.executable, *start, str(SCRIPT), str(home), "--json", str(home.parent / "report.json"), *argv],
                          cwd=home.parent, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=240)


def _rehearse(home, *argv, **launch):
    done, report = _run(home, *argv, **launch), home.parent / "report.json"
    return done, json.loads(report.read_text(encoding="utf-8")) if report.exists() else None


def _script():
    spec = importlib.util.spec_from_file_location("linear_rehearse", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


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
    """t_21816ec3: an oversize title, body and comment and two pattern matches, each named by every reader."""
    with contextlib.closing(kb.connect()) as conn:
        def card(title, **kw):
            return kb.create_task(conn, title=f"{MARK} {title}", **kw)
        good, closed = card("good"), card("closed")
        big = card("big", body=MARK + "x" * 62_616)                    # over the compact profile's body cap
        behind = kb.add_comment(conn, big, "lane-a", f"{MARK} waits for its card")
        both = card("t" * 512, body=f"{MARK} key {FAKE_SECRET}")       # title over the cap AND a pattern match
        child = card("child")
        key = kb.add_comment(conn, good, "lane-a", f"{MARK} token {FAKE_SECRET}")
        long = kb.add_comment(conn, good, "lane-a", MARK + "x" * 62_616)   # over the comment cap
        kb.add_comment(conn, good, "lane-a", f"{MARK} fine")
        kb.link_tasks(conn, closed, good, kind="derived-from")         # history: withheld
        kb.link_tasks(conn, big, child)                                # a refused card gates one that goes
        kb.link_tasks(conn, good, both, kind="derived-from")           # and one that waits for a refused card
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (closed,))
    _clean_board("side-board")

    done, report = _rehearse(home)
    assert done.returncode == 0, done.stdout + done.stderr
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
        [both, "title", "egress:field_unapproved"], [good, f"comment:{key}", "egress:secret_pattern"],
        [good, f"comment:{long}", "egress:field_unapproved"]])
    assert main["refusal_codes"] == {"egress:field_unapproved": 3, "egress:secret_pattern": 2}
    assert main["waiting"] == {"comment": 1, "link": 1} and behind != key
    assert main["sent"] == {"card": 2, "comment": 1, "link": 1} and main["local"] == {"card": 4, "comment": 4, "link": 2}
    # What a refused text does: the rest is sent exactly and comes back exactly, the refused cards as named stubs.
    assert len(main["checks"]) == 5 and all(main["checks"].values()), done.stdout
    assert main["checkpoint"] == "clean" and main["cold"]["staged"] == 4 and main["cold"]["named"] == main["refused"]
    assert "cold_no_checkpoint" not in main and main["claims_refused"] == {"linear_parent_pending": 1, "linear_pending": 3}
    assert ("EFFECT of 5 refused text(s): the rest of the board synced; waiting behind a refused card: comment=1, link=1. The "
            "checkpoint is clean; a cold rebuild from it gets back 4 of 4 cards, 2 of them as a stub") in done.stdout


@pytest.mark.parametrize("rewritten", [True, False])
def test_one_refused_comment_stops_the_checkpoint_of_the_whole_board(home, rewritten):
    parent, child = _clean_board("side-board", comments=2)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        kb.add_comment(conn, child, "lane-a", MARK + "x" * 62_616)     # over the comment cap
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


@pytest.mark.slow_test(180, reason="a real rehearsal of 230 comments beside a writer: 17 s alone, 77-104 s on a crowded CPU")
def test_a_card_past_linears_limit_refused_texts_and_writers_that_never_stop(tmp_path):
    """t_721ce4c3, small: more comments than a card may create in one run, while the board is written ten times a second.
    t_a37f8f66: with a refused title and a refused comment, every check still passes, and none by looking away."""
    home = tmp_path / "made"
    done, report = _rehearse(home, "--synthetic", "230", "--write-every", "0.1")
    assert done.returncode == 0, done.stdout + done.stderr
    (board,) = report["boards"]
    assert len(board["checks"]) == 8 and all(board["checks"].values()) and board["most_comments"] > 230, done.stdout
    assert [s["paced"] for s in board["syncs"]][:2] == [True, True] and board["excluded"] == 2_000
    writers = board["writers"]
    assert writers["confirmed_syncs"] == writers["before_checkpoint"] == len(board["syncs"]), done.stdout
    # The second sync's own write changes the title-refused card, so the third tries its comments before the card: each is
    # refused with the card's code, and is still no refused text of its own.
    (title, comment), stub = board["refused"], "t_00000001"
    assert title == [stub, "title", "egress:field_unapproved"], done.stdout
    assert comment[0] == "t_00000003" and comment[2] == "egress:secret_pattern", done.stdout
    assert board["cold"]["named"] == board["refused"] and list(board["cold"]["behind"]) == [stub]
    comments, links = board["cold"]["behind"][stub]
    assert 126 < comments <= board["waiting"]["comment"] and links == board["waiting"]["link"] == 1, done.stdout
    assert not {stub, comment[0]} & set(writers["not_named"]) and writers["quiet_sync"] == [], done.stdout
    (home.parent / "report.json").unlink()
    again = _run(home, "--synthetic", "1")
    assert again.returncode == 2 and "--synthetic makes a new one" in again.stderr


def test_the_syncs_go_on_through_a_quota_pause(home):
    """t_a15419c4: a sync that pauses for the request quota exits 0 with cards still to send, and that is no end."""
    (home / "config.yaml").write_text(_script().SYNTHETIC, encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        for n in range(60):
            kb.add_comment(conn, kb.create_task(conn, title=f"{MARK} card {n}"), "lane-a", f"{MARK} note")
    done, report = _rehearse(home, "--write-every", "3600", quota=(120, 61))
    (board,) = report["boards"]
    assert done.returncode == 0 and all(board["checks"].values()), done.stdout + done.stderr
    paused = [s["quota_paused"] for s in board["syncs"]]
    assert paused.count(True) > 1 and paused[0] and not paused[-1] and report["provider"]["hourly_quota"] == 120, done.stdout
    assert f"request quota: {paused.count(True)} sync(s) paused for it; drained in " in done.stdout


def test_a_poll_the_quota_cut_short_fails_no_rehearsal(home):
    """t_60cb3448: such a sync writes no checkpoint, by design; every other sync has to. Here the
    second sync's poll reads the first of its two pages, and others have taken the rest."""
    (home / "config.yaml").write_text(_script().SYNTHETIC, encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        for n in range(60):
            kb.create_task(conn, title=f"{MARK} card {n}")
    done, report = _rehearse(home, "--write-every", "3600", quota=(5000, 5000, "Issues:2"))
    (board,) = report["boards"]
    assert [(s["quota_paused"], s["confirmed"]) for s in board["syncs"]][:2] == [(False, True), (True, False)], done.stdout
    assert done.returncode == 0 and all(board["checks"].values()), done.stdout + done.stderr
    assert all(s["confirmed"] for s in board["syncs"] if not s["quota_paused"]) and not board["syncs"][-1]["quota_paused"]


@pytest.mark.parametrize("hourly, drained", [(600, True), (1, False)])
def test_a_paused_poll_with_nothing_to_send_is_no_end(home, hourly, drained):
    """t_60cb3448: the first request takes the last of the quota, so the poll waits, and no card is in scope. (A board with
    no card in scope never passes: its checkpoint stays pending.)"""
    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title=f"{MARK} closed")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (card,))
    done, report = _rehearse(home, "--board", "default", quota=(hourly, 1))
    (board,) = report["boards"]
    paused = [s["quota_paused"] for s in board["syncs"]]
    assert paused[0] and paused[-1] != drained and len(paused) <= _script().MAX_SYNCS, done.stdout + done.stderr
    assert board["checks"]["readback exact"] if drained else board["checks"] == {"no send of unknown outcome": True}, done.stdout
    assert done.returncode == (1 if drained else 3) and report["provider"]["over_quota"] == 0, done.stdout


def test_a_board_that_still_waits_for_the_quota_is_not_finished(home):
    """t_c3df0ca3: no FAIL for records that were never sent. The syncs and the claims share one quota record on the
    fake's clock, so none of them asks blind while nothing is left."""
    (home / "config.yaml").write_text(_script().SYNTHETIC, encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        for n in range(60):
            kb.create_task(conn, title=f"{MARK} card {n}")
    done, report = _rehearse(home, "--write-every", "3600", "--claims-per-hour", "240", quota=(30, 30))
    (board,) = report["boards"]
    assert report["provider"]["over_quota"] == 0 and board["claims"]["refused"]["linear_quota_paced"] > 0, done.stdout
    assert done.returncode == 3 and len(board["syncs"]) == _script().MAX_SYNCS, done.stdout + done.stderr
    assert board["not_finished"]["card"] > 0 and "NOT FINISHED  rehearsal" in done.stdout, done.stdout
    assert "readback exact" not in board["checks"] and "FAIL" not in done.stdout, done.stdout


def test_each_board_has_its_own_quota(home):
    """t_60cb3448: what the checks of the first board spent is not taken from the second. Its cold rebuild takes
    all there is, as that of a large board may."""
    _clean_board("default")
    _clean_board("side-board")
    done, report = _rehearse(home, quota=(5000, 5000, "RecoveryIssues:1"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert [board["syncs"][0]["quota_paused"] for board in report["boards"]] == [False, False], done.stdout


def test_every_text_the_board_remembers_as_refused_is_counted(home):
    """t_a15419c4: by the hash of a known secret value, as the checkpoint reads it. The text itself looks harmless, and the
    sync names the first such field only."""
    _clean_board("default", comments=1)
    texts = [f"{MARK} remembered title", f"{MARK} remembered body"]
    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title=texts[0], body=texts[1])
        for text in texts:
            sr._mark_known(conn, lo.text_hash(text))
    done, report = _rehearse(home, "--board", "default")
    (board,) = report["boards"]
    assert board["refused"] == [[card, "body", "egress:secret_pattern"], [card, "title", "egress:secret_pattern"]], done.stdout
    assert done.returncode == 0 and all(board["checks"].values()), done.stdout + done.stderr


def test_claims_beside_the_syncs(home):
    """t_1de85055: the real claim door while the board syncs. A claim's flush that writes the checkpoint, the fault of
    2026-12-28, is counted: no clock is needed to see it."""
    (home / "config.yaml").write_text(_script().SYNTHETIC, encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        for n in range(16):
            kb.create_task(conn, title=f"{MARK} card {n}")
    done, report = _rehearse(home, "--write-every", "0.2", "--claims-per-hour", "1200")
    (board,) = report["boards"]
    claims, writers, syncs = board["claims"], board["writers"], board["syncs"]
    assert claims["checkpoints"] == 0, done.stdout + done.stderr
    assert all(s["confirmed"] != s["ended_by_claim"] for s in syncs) and syncs[-1]["confirmed"], done.stdout + done.stderr
    assert writers["before_checkpoint"] == len(syncs), done.stdout
    assert claims["failed"] == "" and claims["after_its_sync"] >= 40 and claims["claimed"] > 30, done.stdout
    assert claims["tried"] == claims["claimed"] + sum(claims["refused"].values()), done.stdout
    # The first sync enrols, the last one follows the last claim.
    assert claims["sync_seconds"] == [s["seconds"] for s in syncs[1:-1]], done.stdout
    checks = board["checks"]
    assert len(checks) == 13 and all(ok for name, ok in checks.items() if " over " not in name), done.stdout
    assert checks["no claim waited over 10 s"] == (claims["wait_max"] <= 10), done.stdout   # the host's load, not this test's
    assert MARK not in done.stdout + done.stderr + json.dumps(report)
    assert claims["asked_per_hour"] == 1200 and "claim rate: 1200 an hour asked for, " in done.stdout, done.stdout
    assert sum(map(len, claims["pending"].values())) == claims["refused"].get("linear_pending", 0), done.stdout
    assert f"claims: tried={claims['tried']} claimed={claims['claimed']} refused: " in done.stdout
    with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'running'").fetchone() == (0,)   # each was released
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == claims["claimed"]


# (card, an earlier sync left it with nothing to send, seconds, refusal code, changed again during the claim)
FINE = [("t_01", True, 0.2, "", False)] * 40   # as many as a rehearsal needs


@pytest.mark.parametrize("took, syncs, checkpoints, verdicts", [
    (FINE, [59.0, 12.0], 0, [True, True, True, True, True]),
    ([*FINE, ("t_02", True, 10.1, "", False)], [59.0], 0, [False, True, True, True, True]),
    (FINE, [12.0, 60.1], 0, [True, False, True, True, True]),
    ([*FINE, ("t_02", True, 0.2, "linear_pending", False)], [1.0], 0, [True, True, False, True, True]),
    ([*FINE, ("t_02", True, 0.2, "linear_pending", True)], [1.0], 0, [True, True, True, True, True]),    # written again meanwhile
    ([*FINE, ("t_02", False, 0.2, "linear_pending", False)], [1.0], 0, [True, True, True, True, True]),  # no sync has sent it yet
    ([*FINE, ("t_02", True, 0.2, "linear_conflict", False)], [1.0], 0, [True, True, True, True, True]),
    ([("t_01", False, 0.2, "", False)] * 40, [1.0], 0, [True, True, False, True, False]),
    ([*FINE[1:], ("t_02", False, 0.2, "", False)], [1.0], 0, [True, True, True, True, False]),   # the syncs ran out first
    (FINE, [1.0], 1, [True, True, True, False, True]),
    ([], [], 0, [False, False, False, False, False]),
])
def test_what_fails_a_rehearsal_with_claims(home, took, syncs, checkpoints, verdicts):
    script = _script()
    claims = script.Claims("default", 254, linear_fake.Clock())
    claims.took, claims.beside = took, syncs
    assert list(script.claim_checks(claims.report(checkpoints)).values()) == verdicts


def test_what_was_measured_still_fails_a_board_that_is_not_finished(home):
    """Too few claims after a sync is what a long quota pause looks like; a slow claim or an unsent card is not."""
    script = _script()
    claims = script.Claims("default", 254, linear_fake.Clock())
    claims.beside = [1.0]

    def failing(*took):
        claims.took = list(took)
        return [name for name, ok in script.claim_checks(claims.report(0), finished=False).items() if not ok]

    assert failing(("t_01", False, 0.2, "linear_quota_paced", False)) == [] == failing(FINE[0])
    assert failing(("t_01", False, 10.1, "", False)) == ["no claim waited over 10 s"]
    assert failing(("t_01", True, 0.2, "linear_pending", False)) == [script.NOT_PENDING]
    assert failing() == []   # no card was ready
    assert not script.claim_checks(claims.report(1), finished=False)[script.NO_CHECKPOINT]
    claims.failed = "OperationalError"
    assert failing() == [script.WAITED, script.NO_CHECKPOINT]


@pytest.mark.parametrize("syncs, at, landed, lost, after, known", [
    (1, "WriteBatch:1", False, True, 0, False),    # the quota is gone too: the sync cannot read back, and names no such send
    (1, "WriteBatch:1", True, True, 0, False),
    (2, "WriteBatch:1", False, True, 5000, False),   # the first sync names it, the second only waits
    (2, "WriteBatch:1", True, True, 5000, True),   # read back in Linear; what is written later is a new send
    (3, "WriteBatch:1", False, True, 5000, True),   # sent again by the second sync
    (1, "WriteBatch:1", False, False, 0, True),   # refused for the quota: not sent
])
def test_a_send_of_unknown_outcome_fails_a_board_that_is_not_finished(home, monkeypatch, syncs, at, landed, lost, after, known):
    """Request ``at`` gets no reply (``lost``; ``landed``: Linear did it) and leaves ``after`` requests of the quota. The last
    sync finds none left."""
    script, fake, build = _script(), MeteredLinear(), lt.build
    real_verb, post, asked, runs = script.verb, fake.post, [], []

    def cut(url, body, headers, timeout):
        op = json.loads(body)["operationName"]
        asked.append(op)
        if f"{op}:{asked.count(op)}" != at:
            return post(url, body, headers, timeout)
        if landed or not lost:
            fake.drain(5000 if landed else 0)
            reply = post(url, body, headers, timeout)
        fake.drain(after)
        if lost:
            raise ConnectionResetError
        return reply

    def verb(*argv):
        runs.append(argv)
        if len(runs) == syncs > 1:
            lq.Quota(script.Login()).file.change(wait_until=lq.now() + 300)
        done = real_verb(*argv)
        with contextlib.closing(kb.connect()) as conn:   # the card waits again, with a comment
            kb.edit_task(conn, card, title=f"{MARK} card after sync {len(runs)}")
            kb.add_comment(conn, card, "lane-a", f"{MARK} after sync {len(runs)}")
        return done

    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title=f"{MARK} card")
    fake.org, probe = "space-one", script.Probe()
    for module, name in ((lo, "_refusal"), (lo, "_confirm"), (lo, "enroll"), (cp, "publish"), (lt.LinearTransport, "send_batch")):
        monkeypatch.setattr(module, name, getattr(module, name))   # put back after the test: ``install`` replaces them
    probe.install()
    monkeypatch.setattr(lq, "now", lambda: time.time() + fake.skipped)
    monkeypatch.setattr(lt, "build", lambda e, **_kw: build(e, post=cut, token_source=script.Login()))
    monkeypatch.setattr(script, "verb", verb)
    monkeypatch.setattr(script, "MAX_SYNCS", syncs)
    settings = script.boards_of(home, ["default"], [])["default"]
    report = script.rehearse("default", settings, fake, probe, home, home.parent)
    assert "not_finished" in report and report["checks"] == {script.KNOWN_OUTCOME: known}, (report, asked)
    assert report["syncs"][-1]["uncertain"] == ([] if known else [card])


def test_the_waits_of_claims_refused_for_unsent_changes(home):
    """Before a sync first left the card with nothing to send and after it, the longest first; no other refusal."""
    script = _script()
    claims = script.Claims("default", 254, linear_fake.Clock())
    claims.took = [("t_01", False, 0.4, "linear_pending", False), ("t_02", False, 16.5, "linear_pending", False),
                   ("t_03", False, 9.0, "", False), ("t_02", True, 2.0, "linear_pending", True),
                   ("t_04", True, 8.0, "linear_quota_paced", False)]
    report = claims.report(0)
    assert report["pending"] == {"before": [["t_02", 16.5], ["t_01", 0.4]], "after": [["t_02", 2.0]]}
    assert script.pending_line(report) == (
        "claims refused linear_pending: before the card's first sync 2 of 3 (waited 16.5 0.4 s; 1 reached the 15 s flush "
        "limit), after the card's first sync 1 of 2 (waited 2.0 s; 0 reached the 15 s flush limit)")


def test_the_claim_rate_is_on_the_fakes_clock(home):
    """The minute a rehearsal skips between two syncs has its claims too, and no more than those."""
    with contextlib.closing(kb.connect()) as conn:
        for n in range(4):   # one for each thread
            kb.create_task(conn, title=f"{MARK} card {n}")
    clock = linear_fake.Clock()
    claims = _script().Claims("default", 240, clock)
    claims._claim = lambda _conn, card: (card, False, 0.0, "", False)
    claims.start()
    try:
        wait_until(lambda: claims.failed or claims.took, timeout=60)
        clock.sleep(59)
        wait_until(lambda: claims.failed or len(claims.took) >= 4, timeout=60)
    finally:
        claims.stop()
    report = claims.report(0)
    assert claims.failed == "" and report["tried"] == 4 and report["hours"] == 59 / 3600


def test_the_writers_leave_a_claimed_card_to_its_claim(home):
    """A link to it is refused, and that stops no writer; its status is not theirs to change."""
    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title=f"{MARK} claimed")
        run = kb.claim_task(conn, card).current_run_id
        writers = _script().Writers("default", 0.001, {})
        writers.start()
        try:
            wait_until(lambda: writers.failed or writers.writes >= 10, timeout=60)
        finally:
            writers.stop()
        task = kb.get_task(conn, card)
        assert writers.failed == "" and (task.status, task.current_run_id) == ("running", run)


def test_claims_need_the_writers(home):
    done, report = _rehearse(home, "--claims-per-hour", "254")
    assert done.returncode == 2 and "--claims-per-hour needs --write-every" in done.stderr and report is None


TITLE, TOKEN = [("title", "egress:field_unapproved")], [("comment", "egress:secret_pattern")]
REFUSED = {("card", "t_01"): ("t_01", TITLE), ("comment", "7"): ("t_03", TOKEN)}
BEHIND = {("comment", "5"): ("t_01", []), ("link", "t_00>t_01"): ("t_01", [])}
QUIET = ["pending t_00: link t_00>t_01: egress:field_unapproved:title", "pending t_01: comment 5: egress:field_unapproved:title",
         "pending t_03: comment 7: egress:secret_pattern:comment", "checkpoint: confirmed generation=9"]


def test_what_a_rebuild_has_to_name_of_a_board_with_refused_texts():
    """By the revision of its checkpoint: a later write may be named, an earlier one has to be, a refused one is listed
    as a text and what waits for its card is listed behind it."""
    pending = REFUSED | BEHIND | {("comment", "9"): ("t_01", []), ("comment", "8"): ("t_03", []), ("card", "t_04"): ("t_04", [])}
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE kanban_capture_dirty (kind, key, generation)")
        conn.executemany("INSERT INTO kanban_capture_dirty VALUES (?, ?, ?)",
                         [(*ref, 11 if ref in {("comment", "9"), ("card", "t_04")} else 10) for ref in pending])
        assert _script().missing(conn, pending, 10) == (
            {"t_01": {"comment": [5], "link": ["t_00"]}}, {"t_03"}, {"t_03", "t_04"})


@pytest.mark.parametrize("rc, out, after, fault", [
    (3, QUIET, REFUSED | BEHIND, []),
    (3, QUIET, REFUSED | BEHIND | {("comment", "8"): ("t_03", [])}, ["comment 8: not sent"]),
    (3, [*QUIET, "pending t_04: newer local change"], REFUSED | BEHIND, ["pending t_04: other"]),
    (3, [*QUIET, "pending t_03: send_uncertain: LinearError"], REFUSED | BEHIND, ["pending t_03: LinearError"]),
    (3, [*QUIET, "conflict t_03: readback_mismatch"], REFUSED | BEHIND, ["conflict t_03: readback_mismatch"]),
    (3, QUIET[:2] + QUIET[3:], REFUSED | BEHIND, ["t_03: its refused text is not printed"]),
    (3, QUIET, BEHIND | {("card", "t_01"): ("t_01", TITLE)}, ["the refused texts are not the ones from before",
                                                              "pending t_03: comment 7: egress:secret_pattern:comment"]),
    # Right card and code, wrong record; right record, wrong card; a waiting record with a code its card does not have.
    (3, [*QUIET[:2], "pending t_03: comment 8: egress:secret_pattern:comment", QUIET[3]], REFUSED | BEHIND,
     ["pending t_03: comment 8: egress:secret_pattern:comment"]),
    (3, [*QUIET, "pending t_01: comment 7: egress:secret_pattern:comment"], REFUSED | BEHIND,
     ["pending t_01: comment 7: egress:secret_pattern:comment"]),
    (3, [*QUIET, "pending t_01: comment 5: egress:secret_pattern:comment"], REFUSED | BEHIND,
     ["pending t_01: comment 5: egress:secret_pattern:comment"]),
    (3, [*QUIET, "pending t_02: link t_00>t_01: egress:field_unapproved:title"], REFUSED | BEHIND,
     ["pending t_02: link t_00>t_01: egress:field_unapproved:title"]),
    (3, [*QUIET, "pending t_01: link t_00>t_01: egress:field_unapproved:title"], REFUSED | BEHIND, []),   # its other end
    (3, QUIET[:3], REFUSED | BEHIND, ["no confirmed checkpoint"]),
    (3, [*QUIET[:3], "checkpoint: unavailable: comment 9: why"], REFUSED | BEHIND,
     ["no confirmed checkpoint: unavailable: comment 9: why"]),
    (0, QUIET, REFUSED | BEHIND, ["exit 0"]),
])
def test_a_quiet_sync_may_leave_the_refused_texts_and_nothing_else(rc, out, after, fault):
    assert _script().quiet_sync_faults(rc, "\n".join(out), REFUSED | BEHIND, after) == fault


def test_a_quiet_sync_of_a_board_with_no_refused_text_leaves_nothing():
    faults = _script().quiet_sync_faults
    assert faults(0, QUIET[3], {("comment", "8"): ("t_03", [])}, {}) == []
    assert faults(3, QUIET[3], {}, {}) == ["exit 3"]


def test_a_record_that_is_sent_and_differs_in_linear_is_named():
    """What the quiet sync confirmed on the board has to be in the provider's own store too."""
    local = {("comment", "7"): ("t_03", "a"), ("comment", "8"): ("t_03", "b"), ("card", "t_01"): "c", ("card", "t_02"): "d"}
    remote = {("comment", "8"): ("t_03", "old"), ("card", "t_02"): "d", ("link", "t_01>t_02"): "blocks"}
    assert _script().differing(local, remote, {("card", "t_01"): ("t_01", TITLE)}) == [
        "comment 7", "comment 8", "link t_01>t_02"]


def test_an_unnamed_comment_the_board_lists_as_unsent_is_no_difference():
    """t_c3df0ca3: a comment goes out before the index that names it, and the quota may end between the two."""
    script, fake, rid = _script(), MeteredLinear(), str(uuid.uuid4())
    fake._IssueCreate({"input": {"id": "issue-1", "title": "a", "description": "", "priority": 0, "stateId": "state-ready",
                                 "teamId": "team-one"}})
    fake._AttachmentCreate({"input": {"issueId": "issue-1", "url": f"{lt.URL_ROOT}ns/t_01", "title": "", "metadata": {
        "schema": lt.SCHEMA, "task_id": "t_01", "comments": {}, "links": {}}}})
    fake._CommentCreate({"input": {"id": lt.linear_id(rid), "issueId": "issue-1", "body": "b"}})
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE kanban_linear_out_sent (kind, key, remote_id)")
        conn.execute("INSERT INTO kanban_linear_out_sent VALUES ('comment', '7', ?)", (rid,))

        def unnamed(pending):
            records = script.provider_records(fake, {"team_id": "team-one", "namespace": "ns"}, script.unsent_comments(conn, pending))
            return ("unnamed comment on", "t_01") in records

        assert not unnamed({("comment", "7"): ("t_01", [])})
        assert unnamed({}) and unnamed({("comment", "8"): ("t_01", []), ("card", "t_01"): ("t_01", [])})


def test_the_cards_a_rebuild_may_leave_out():
    """t_c3df0ca3: changed and not in Linear, or listed as unread by the checkpoint. A refused one comes back as a stub."""
    pending = {("card", "t_01"): ("t_01", TITLE), ("card", "t_02"): ("t_02", []), ("card", "t_03"): ("t_03", []),
               ("card", "t_04"): ("t_04", []), ("comment", "7"): ("t_05", [])}
    remote = {("card", "t_03"): "sent earlier", ("card", "t_04"): "sent, not read back", ("card", "t_05"): "in Linear"}
    unread = {"cards": ["t_04"], "comments": [], "links": []}
    not_rebuilt = _script().not_rebuilt
    assert not_rebuilt(pending, remote, {"checkpoint_as_of": {"at": 1, "cards": {}, "unread": unread}}) == {"t_02", "t_04"}
    assert not_rebuilt(pending, remote, {}) == not_rebuilt(pending, remote, None) == {"t_02"}


def test_writers_on_a_board_without_checkpoint_as_of_are_a_failure(home):
    """No timed write lands in this run: the one the script makes before each checkpoint is enough, on any machine."""
    _clean_board("side-board")
    done, report = _rehearse(home, "--board", "side-board", "--write-every", "3600")
    (board,) = report["boards"]
    assert done.returncode == 1 and board["checks"]["readback exact"], done.stdout + done.stderr
    assert not board["checks"]["every sync confirmed the checkpoint while the board was written"], done.stdout
    writers = board["writers"]
    assert writers["confirmed_syncs"] == 0 and writers["writes"] == writers["before_checkpoint"] == len(board["syncs"]), done.stdout


@pytest.mark.slow_test(240, reason="a whole rehearsal of 125 cards in a subprocess, twice enrolled: past 60 s on a loaded CI host")
def test_a_board_enrolled_before_and_rolled_back(tmp_path):
    """t_3d8f660f: the fake has only what the copy says of the earlier enrolment, and the eight checks hold."""
    home = tmp_path / "made"
    done, report = _rehearse(home, "--synthetic", "130", "--cards", "125", "--enrolled-before", "--write-every", "0.1")
    assert done.returncode == 0, done.stdout + done.stderr
    (board,) = report["boards"]
    assert len(board["checks"]) == 8 and all(board["checks"].values()) and board["left_behind"] == [], done.stdout
    earlier = board["earlier"]
    # without the card whose title is refused and its link; that card, that link and the refused comment have an id each
    assert (earlier["cards"], earlier["links"], earlier["unconfirmed"], earlier["made_up_texts"]) == (124, 24, 43, 10)
    assert earlier["not_made"] == [] and earlier["comments"] < board["sent"]["comment"], done.stdout
    assert board["requests"]["total"] < 300, done.stdout                     # 124 issues are read, not made again


def test_a_rolled_back_copy_whose_closed_card_is_out_of_scope_fails_and_is_named(home, monkeypatch):
    parent, child = _clean_board("side-board", comments=3)
    assert _rehearse(home, "--board", "side-board")[0].returncode == 0
    fake, build = MeteredLinear(), lt.build
    fake.org = "space-one"
    monkeypatch.setattr(lt, "build", lambda e, **_kw: build(e, post=fake.post, token_source=lambda: "synthetic"))
    with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE id = (SELECT MAX(id) FROM task_comments)")   # retained: Linear keeps it
    assert _script().verb("--board", "side-board", "linear-unenrol")[0] == 0
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        kb.edit_task(conn, parent, body=f"{MARK} another text")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (child,))
    copy = home.parent / "again"
    shutil.copytree(home, copy)
    (home.parent / "report.json").unlink()
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert done.returncode == 1 and board["checkpoint"] == "pending" and board["left_behind"] == [child], done.stdout
    assert "checkpoint=not confirmed (unavailable: local changes, pause or conflicts remain)\n" in done.stdout
    assert f"issues that no longer follow their card: 1: {child}" in done.stdout and MARK not in done.stdout + done.stderr
    assert not board["checks"]["readback exact"]

    config = (copy / "config.yaml").read_text(encoding="utf-8")
    (copy / "config.yaml").write_text(config.replace("namespace: rehearsal-side\n", "namespace: rehearsal-side\n"
                                                     "        reenrol_continues: true\n"), encoding="utf-8")
    (home.parent / "report.json").unlink()
    done, report = _rehearse(copy, "--board", "side-board")
    (board,) = report["boards"]
    assert done.returncode == 0 and all(board["checks"].values()) and board["left_behind"] == [], done.stdout + done.stderr
    assert board["earlier"] == {"cards": 2, "comments": 3, "links": 1, "made_up_texts": 1, "unconfirmed": 0, "uncertain": [],
                                "not_made": [], "most_comments": 3}
    assert board["sent"] == {"card": 2, "comment": 3, "link": 1}


def _rolled_back(home, monkeypatch, unread, refused=False, stateless=False, comments=3):
    """The side board, enrolled and rolled back; the read-back of the last send of card ``unread(parent, child)`` never
    came. ``refused``: the parent was never sent, its title was too long until now.
    ``stateless``: its send was begun and refused, the team had no such workflow state then.
    ``(parent, child, its table of what was confirmed)``."""
    config = (home / "config.yaml").read_text(encoding="utf-8")
    (home / "config.yaml").write_text(config.replace("namespace: rehearsal-side\n", "namespace: rehearsal-side\n"
                                                     "        reenrol_continues: true\n"), encoding="utf-8")
    parent, child = _clean_board("side-board", comments=comments)
    fake, build = MeteredLinear(), lt.build
    fake.org = "space-one"
    monkeypatch.setattr(lt, "build", lambda e, **_kw: build(e, post=fake.post, token_source=lambda: "synthetic"))
    if refused:
        with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET title = ? WHERE id = ?", (MARK + "x" * 512, parent))
    if stateless:
        with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (parent,))
            conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (child,))
        monkeypatch.setattr(linear_fake, "STATES", tuple(s for s in linear_fake.STATES if s != "Ready"))
    unsent = refused or stateless
    assert _script().verb("--board", "side-board", "linear-sync")[0] == (3 if unsent else 0)
    assert _script().verb("--board", "side-board", "linear-unenrol", *(["--name", parent] if unsent else []))[0] == 0
    card = unread(parent, child)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        (confirmed,), = conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'kanban_linear_out_unenrolled_*_confirmed'")
        with kb.write_txn(conn):
            conn.execute(f'DELETE FROM "{confirmed}" WHERE kind = \'card\' AND key = ?', (card,))
            conn.execute("UPDATE kanban_linear_out_text SET sent_hash = hash, hash = NULL WHERE card = ? AND hash IS NOT NULL", (card,))
    return parent, child, confirmed


@pytest.mark.parametrize("end, retitled", [("child", False), ("child", True), ("parent", False), ("parent", True)])
def test_a_confirmed_link_with_a_card_that_was_sent_and_never_confirmed(home, monkeypatch, end, retitled):
    """t_a15419c4, t_60cb3448: Linear has the link, so it has both cards, and the link's removal since then goes through."""
    parent, child, _ = _rolled_back(home, monkeypatch, lambda parent, child: child if end == "child" else parent)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        kb.unlink_tasks(conn, parent, child)
        if retitled:
            kb.edit_task(conn, child if end == "child" else parent, title=f"{MARK} another title")
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert board["earlier"]["links"] == 1 and board["earlier"]["not_made"] == [], done.stdout
    assert done.returncode == 0 and all(board["checks"].values()) and board["refused"] == [], done.stdout + done.stderr
    assert board["sent"] == {"card": 2, "comment": 3}


def test_a_confirmed_link_whose_parent_was_refused(home, monkeypatch):
    """t_60cb3448: the parent has a reserved id and no issue. Linear has the link all the same, and no such card."""
    parent, child, _ = _rolled_back(home, monkeypatch, lambda parent, child: parent, refused=True)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        kb.unlink_tasks(conn, parent, child)
        kb.edit_task(conn, parent, title=f"{MARK} short enough")
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert (board["earlier"]["cards"], board["earlier"]["links"], board["earlier"]["not_made"]) == (1, 1, []), done.stdout
    assert done.returncode == 0 and all(board["checks"].values()) and board["sent"] == {"card": 2, "comment": 3}, done.stdout


def test_a_confirmed_link_whose_parent_was_begun_and_never_created(home, monkeypatch):
    """Prism 5723ff04abe1: the hash of a text is stored before its send, so it is no proof of an issue. The rehearsal
    creates the parent for the first time, and its report names it."""
    parent, _, _ = _rolled_back(home, monkeypatch, lambda parent, child: parent, stateless=True)
    with contextlib.closing(kb.connect(board="side-board")) as conn:
        assert conn.execute("SELECT COUNT(sent_hash), COUNT(hash) FROM kanban_linear_out_text WHERE card = ?",
                            (parent,)).fetchone()[:] == (3, 0)
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    earlier = board["earlier"]
    assert (earlier["cards"], earlier["links"], earlier["uncertain"], earlier["not_made"]) == (1, 1, [parent], []), done.stdout
    assert f"no reply kept): {parent};" in done.stdout
    assert done.returncode == 0 and all(board["checks"].values()), done.stdout + done.stderr


def test_a_confirmed_comment_of_a_card_that_was_sent_and_never_confirmed(home, monkeypatch):
    """t_60cb3448: the link is not confirmed either, only the comments tell that Linear has the card."""
    _, child, confirmed = _rolled_back(home, monkeypatch, lambda parent, child: child)
    with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
        conn.execute(f'DELETE FROM "{confirmed}" WHERE kind = \'link\'')
        comments = conn.execute(f'SELECT COUNT(*) FROM "{confirmed}" WHERE kind = \'comment\'').fetchone()[0]
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    earlier = board["earlier"]
    assert (earlier["cards"], earlier["comments"], earlier["not_made"]) == (2, comments, []) and comments == 3, done.stdout
    assert done.returncode == 0 and all(board["checks"].values()), done.stdout + done.stderr


def test_a_rolled_back_copy_that_lacks_a_sent_comment_fails_at_once(home, monkeypatch):
    """t_48f28107: 14 syncs ran before, none confirmed, and the reason was in none of the lines."""
    _rolled_back(home, monkeypatch, lambda parent, child: parent)
    with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
        gone, = conn.execute("SELECT MAX(id) FROM task_comments").fetchone()
        conn.execute("DELETE FROM task_comments WHERE id = ?", (gone,))
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert done.returncode == 1 and board["syncs"] == [], done.stdout + done.stderr
    assert f"STOPPED: 1 record(s) of the earlier enrolment could not be made: comment {gone}\n" in done.stdout


def test_a_stopped_rehearsal_reports_every_missing_record_as_json(home, monkeypatch):
    """t_c59cf230: the printed line stops at 20 of them, the report is where the others are."""
    _rolled_back(home, monkeypatch, lambda parent, child: parent, comments=25)
    with contextlib.closing(kb.connect(board="side-board")) as conn, kb.write_txn(conn):
        gone = {f"comment {cid}" for cid, in conn.execute("SELECT id FROM task_comments")}
        conn.execute("DELETE FROM task_comments")
    done, report = _rehearse(home, "--board", "side-board")
    (board,) = report["boards"]
    assert len(gone) > 20 and set(board["not_made"]) == gone, board
    assert done.returncode == 1 and f" and {len(gone) - 20} more\n" in done.stdout, done.stdout + done.stderr


def test_refuses_an_enrolled_copy_and_a_linked_file(home):
    _clean_board("side-board", comments=1)
    assert _rehearse(home, "--board", "side-board")[0].returncode == 0
    again, _ = _rehearse(home, "--board", "side-board")
    assert again.returncode == 2 and "this copy is enrolled" in again.stderr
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
    script = _script()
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
    fake.drain(0)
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