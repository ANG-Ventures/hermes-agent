"""Linear backend W6 (t_59f7239f): the four request-cost defects M1 measured (t_0ec9745c).

F1 a revision egress refuses costs no request and does not hold the card's later revisions; F2 a verb flushes at most
``INLINE_CARDS`` cards inline; F3 one OAuth token per expiry, cached in the board owner's home; F4 the issue metadata
record keeps a hash and an id per comment, never its body.

Offline: Linear is W1's recorded GraphQL fake (``FakeLinear``); the token endpoint is a counting fake. Synthetic
boards and text in ``tmp_path``; no network, no credentials.
"""
from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from hermes_cli import kanban_mirror_egress as eg
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, TEAM, FakeLinear, _cli_board, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
REPO = Path(__file__).resolve().parents[2]


def _ops_since(fake, n: int) -> list:
    return [op for op, _ in fake.requests[n:]]


# --- F1: a refused revision costs nothing and holds nothing ------------------------------------------------------

def test_refused_block_comment_costs_no_request_and_the_unblock_still_reaches_linear(tmp_path, monkeypatch,
                                                                                     all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    conn.close()
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", card)
        before_status = kb.get_task(conn, card).status

    n = len(fake.requests)
    step = cli("block", card, "alpha bravo", "--kind", "transient")   # writes a "BLOCKED: alpha bravo" comment
    assert step["exit"] == 0, step
    assert fake.issues[iid]["state"] == "state-blocked"               # the card's status reached Linear
    assert "Comment" not in _ops_since(fake, n) and "CommentCreate" not in _ops_since(fake, n)
    assert "BLOCKED" not in json.dumps(fake.requests[n:])
    with contextlib.closing(kb.connect()) as conn:
        (cid,) = [str(r[0]) for r in conn.execute("SELECT id FROM task_comments WHERE task_id = ?", (card,))]
        assert lo.card_state(conn, card) == lo.PENDING

    n = len(fake.requests)
    step = cli("unblock", card)
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        status = kb.get_task(conn, card).status
    assert status != "blocked" and fake.issues[iid]["state"] == f"state-{status}"   # the status change went
    assert "Comment" not in _ops_since(fake, n)
    assert f"comment {cid}: egress:field_unapproved:comment" in step["stdout"] + step["stderr"]

    n = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 3                                          # still pending: the comment may not leave
    assert f"pending {card}: comment {cid}: egress:field_unapproved:comment" in step["stdout"], step
    assert "Comment" not in _ops_since(fake, n) and "CommentCreate" not in _ops_since(fake, n)
    assert before_status and not fake.comments


def test_refused_card_revision_still_stops_that_card_with_no_request(board_w1):
    conn, fake, tr = board_w1
    a = kb.create_task(conn, title="alpha card", body="")
    assert lo.flush(conn, a, tr).status == lo.CONFIRMED
    kb.edit_task(conn, a, title="Customer invoice 4411 overdue")
    kb.add_comment(conn, a, "lane-a", "alpha bravo")
    n = len(fake.requests)
    out = lo.flush(conn, a, tr)
    assert (out.status, out.reason) == (lo.PENDING, f"card {a}: egress:field_unapproved:title")
    assert fake.requests[n:] == [] and not fake.comments             # nothing read, nothing sent, comment waits


@pytest.fixture
def board_w1(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    conn = kb.connect(tmp_path / "w6.db")
    lo.enroll(conn, NS)
    fake = FakeLinear()
    tr = lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post, sleep=lambda s: None)
    yield conn, fake, tr
    conn.close()


# --- F2: a verb flushes at most INLINE_CARDS cards inline -----------------------------------------------------------

def test_complete_promoting_75_children_flushes_ten_inline_and_sync_confirms_the_rest(tmp_path, monkeypatch,
                                                                                     all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    parent = kb.create_task(conn, title="alpha card", body="")
    children = [kb.create_task(conn, title=eg.synthetic_text(i, 3), body="") for i in range(75)]
    for child in children:
        kb.link_tasks(conn, parent, child)
    assert {kb.get_task(conn, c).status for c in children} == {"todo"}
    conn.close()
    assert cli("linear-sync")["exit"] == 0

    n = len(fake.requests)
    step = cli("complete", parent, "--summary", "alpha bravo")
    assert step["exit"] == 0, step
    inline = len(fake.requests) - n
    assert inline <= 70, (inline, fake.ops()[n:])
    assert (f"linear: pending (left_for_sync: past the inline cap of {lo.INLINE_CARDS} cards; "
            f"{76 - lo.INLINE_CARDS} card(s) left for linear-sync)") in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert {kb.get_task(conn, c).status for c in children} == {"ready"}
        assert lo.card_state(conn, parent) == lo.CONFIRMED             # the targeted card went first
        pending = [c for c in children if lo.card_state(conn, c) == lo.PENDING]
    assert len(pending) == 76 - lo.INLINE_CARDS

    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert {lo.card_state(conn, c) for c in (parent, *children)} == {lo.CONFIRMED}
        assert {fake.issues[_rid(conn, "card", c)]["state"] for c in children} == {"state-ready"}


# --- F3: one token per expiry ----------------------------------------------------------------------------------------

_MINTER = textwrap.dedent("""
    import json, sqlite3, sys
    sys.path.insert(0, sys.argv[1])
    from hermes_cli import kanban_linear_transport as lt, kanban_mirror_sender as kms, linear_client as lc
    count = sys.argv[2]

    def post(url, body, headers, timeout=60.0):
        if url == kms.LINEAR_TOKEN_URL:
            with open(count, "a") as fh:
                fh.write("mint\\n")
            return 200, {}, json.dumps({"access_token": "token-synthetic-w6", "expires_in": 2591999}).encode()
        assert headers["Authorization"] == "Bearer token-synthetic-w6"
        viewer = {"id": "user-app", "organization": {"id": "org-synthetic"}}
        return 200, {}, json.dumps({"data": {"viewer": viewer}}).encode()

    lc.http_post = post
    unbound = lt.build({"team_id": "team-kan", "workspace_id": "org-synthetic", "namespace": "ns"}, post=post)
    unbound.bind(sqlite3.connect(":memory:"))   # the Viewer query: the first request every verb's flush makes
""")


def test_twenty_verbs_in_separate_processes_mint_one_token(tmp_path):
    from hermes_cli import kanban_mirror_sender as kms
    home = tmp_path / "owner-home"
    home.mkdir()
    count = tmp_path / "mints.txt"
    script = tmp_path / "w6_minter.py"
    script.write_text(_MINTER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN", "HERMES_HOME"))}
    env.update({"HERMES_HOME": str(home), kms.ENV_CLIENT_ID: "client-synthetic",
                kms.ENV_CLIENT_SECRET: "secret-synthetic"})
    for _ in range(20):
        done = subprocess.run([sys.executable, str(script), str(REPO), str(count)], env=env, capture_output=True,
                              text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-2000:]
        assert "token-synthetic-w6" not in done.stdout + done.stderr   # never logged
    assert count.read_text().count("mint") == 1
    (cached,) = (home / "cache" / "linear-token").iterdir()
    assert stat.S_IMODE(cached.stat().st_mode) == 0o600
    assert "client-synthetic" not in cached.name


def _cache(tmp_path, monkeypatch, clock, minted, expires=3600.0):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "owner-home"))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)

    def mint():
        minted.append(clock[0])
        return f"token-{len(minted)}", expires
    return lambda: lt.CachedToken("client-synthetic", mint, now=lambda: clock[0])


def test_cached_token_is_reused_until_five_minutes_before_expiry(tmp_path, monkeypatch):
    clock, minted = [1000.0], []
    new = _cache(tmp_path, monkeypatch, clock, minted)
    assert new()() == "token-1"
    clock[0] = 1000.0 + 3600 - lt.TOKEN_EARLY - 1
    assert new()() == "token-1" and len(minted) == 1
    clock[0] += 2
    assert new()() == "token-2" and len(minted) == 2


def test_auth_failure_drops_the_cached_token(tmp_path, monkeypatch, board_w1):
    conn, fake, _tr = board_w1
    clock, minted = [1000.0], []
    source = _cache(tmp_path, monkeypatch, clock, minted)()
    real = fake.post

    def post(url, body, headers, timeout):
        if headers["Authorization"] == "Bearer token-1" and json.loads(body)["operationName"] != "Viewer":
            return 401, {}, b'{"errors": [{"message": "auth", "extensions": {"code": "AUTHENTICATION_ERROR"}}]}'
        return real(url, body, headers, timeout)
    tr = lt.LinearTransport(conn, TEAM, NS, source, ORG, post=post, sleep=lambda s: None)
    a = kb.create_task(conn, title="alpha card", body="")
    assert lo.flush(conn, a, tr).status == lo.PENDING                 # token-1 refused mid-flush
    assert not source.path().exists()
    assert lo.flush(conn, a, tr).status == lo.CONFIRMED and minted == [1000.0, 1000.0]
    assert lt.CachedToken("client-synthetic", lambda: ("never", 1.0), now=lambda: clock[0])() == "token-2"


def test_a_mint_without_expiry_is_not_cached(tmp_path, monkeypatch):
    clock, minted = [1000.0], []
    new = _cache(tmp_path, monkeypatch, clock, minted, expires=None)
    assert new()() == "token-1" and new()() == "token-2"
    assert not (tmp_path / "owner-home" / "cache" / "linear-token").exists()


# --- F4: no comment bodies in the issue metadata record --------------------------------------------------------------

def _record(fake, iid) -> dict:
    return next(iter(fake.issues[iid]["attachments"].values()))["metadata"]


def test_a_card_with_300_comments_keeps_its_record_under_40kb_and_confirms_every_comment(board_w1):
    conn, fake, tr = board_w1
    a = kb.create_task(conn, title="alpha card", body=eg.synthetic_text(1, 12))
    bodies = [eg.synthetic_text(100 + i, 60) for i in range(300)]
    for body in bodies:
        kb.add_comment(conn, a, "lane-a", body)
    assert lo.flush(conn, a, tr).status == lo.CONFIRMED
    assert lo.card_state(conn, a) == lo.CONFIRMED
    meta = _record(fake, _rid(conn, "card", a))
    assert len(meta["comments"]) == 300
    assert len(json.dumps(meta).encode("utf-8")) < 40_000, len(json.dumps(meta))
    sent = json.dumps(meta)
    assert not any(b in sent for b in bodies)
    fresh = lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post, sleep=lambda s: None)
    for key, rid in conn.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'comment'"):
        got = fresh.read("comment", rid)
        want = lo._payload("comment", key, cap._state(conn, "comment", key))
        assert lo._matches(got, want), key


def test_a_comment_edited_in_linear_reads_back_as_the_live_body(board_w1):
    conn, fake, tr = board_w1
    a = kb.create_task(conn, title="alpha card", body="")
    kb.add_comment(conn, a, "lane-a", "alpha bravo")
    assert lo.flush(conn, a, tr).status == lo.CONFIRMED
    (key, rid) = conn.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'comment'").fetchone()
    fake.comments[lt.linear_id(rid)]["body"] = "charlie delta"
    assert tr.read("comment", rid)["state"]["body"] == "charlie delta"


def test_a_record_written_before_w6_with_comment_bodies_still_reads_back(board_w1):
    conn, fake, tr = board_w1
    a = kb.create_task(conn, title="alpha card", body="")
    kb.add_comment(conn, a, "lane-a", "alpha bravo")
    assert lo.flush(conn, a, tr).status == lo.CONFIRMED
    (key, rid) = conn.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'comment'").fetchone()
    meta = _record(fake, _rid(conn, "card", a))
    meta["comments"][key] = {"body": "alpha bravo"}                    # the shape older code wrote
    got = tr.read("comment", rid)
    assert got["state"]["body"] == "alpha bravo"
    fake.comments[lt.linear_id(rid)]["body"] = "charlie delta"
    assert tr.read("comment", rid)["state"]["body"] == "charlie delta"
