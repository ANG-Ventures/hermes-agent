"""Linear backend P1 (t_a5c7df35): one owner-approved real board, active cards only, ``linear-sync --dry-run``.

P1 real text only on a board whose ``kanban.linear.boards.<slug>`` carries ``real_text: {approved_ref: ...}``, and
there only text the runtime's secret redactor (``agent.redact.redact_for_egress``) leaves unchanged. P2 enrolment
takes the active cards and their link closure; the rest are never sent and never pending. P3 a dry run makes no
request and no local change, and its counts are what the next real run sends.

Offline: Linear is W1's recorded GraphQL fake (``FakeLinear``); boards and text in ``tmp_path``; no network, no
credentials. The planted secret is a made-up GitHub-token shape, not a credential.
"""
from __future__ import annotations

import contextlib
import json
import re
import sys

import pytest

from agent.redact import redact_for_egress
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_transport import NS, ORG, TEAM, FakeLinear
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

APPROVED = "1583258346365124713"
ENGLISH = "Please call the vendor about the overdue invoice, then update Margot."
FAKE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"   # a made-up token shape the redactor knows
MUTATING = ("IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate")


def _board(tmp_path, monkeypatch, real_text=None):
    """The ``default`` board on the linear backend; ``real_text``: the raw YAML value of that key (None: absent)."""
    home = tmp_path / "cli-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    extra = f"        real_text: {real_text}\n" if real_text is not None else ""
    (kb.kanban_home() / "config.yaml").write_text(
        "kanban:\n  backend:\n    boards:\n      default: linear\n  linear:\n    boards:\n      default:\n"
        f"        namespace: {NS}\n        team_id: {TEAM}\n        workspace_id: {ORG}\n{extra}", encoding="utf-8")
    kb.init_db()
    return kb.connect()


def _ops(fake, n: int = 0) -> list:
    return [op for op, _ in fake.requests[n:]]


# --- P1: real text only where the owner approved it, and never a secret ----------------------------------------------

def test_p1_without_real_text_a_plain_english_body_is_refused_as_now(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body=ENGLISH)
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert f"pending {card}: card {card}: egress:field_unapproved:body" in step["stdout"], step
    assert "IssueCreate" not in _ops(fake) and ENGLISH not in fake.sent_text()


def test_p1_with_real_text_a_plain_english_card_and_comment_are_sent(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=f'{{approved_ref: "{APPROVED}"}}')
    card = kb.create_task(conn, title="Vendor follow-up for Margot", body=ENGLISH)
    kb.add_comment(conn, card, "lane-a", "Called them; they will reply Monday.")
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    (issue,) = fake.issues.values()
    assert (issue["title"], issue["description"]) == ("Vendor follow-up for Margot", ENGLISH)
    assert [c["body"] for c in fake.comments.values()] == ["Called them; they will reply Monday."]
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


def test_p1_with_real_text_a_planted_secret_is_refused_and_never_requested(tmp_path, monkeypatch,
                                                                            all_assignees_spawnable):
    body = f"Deploy with token {FAKE_SECRET} on the build box."
    assert redact_for_egress(body) != body                             # the repo's own detector trips on it
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=f'{{approved_ref: "{APPROVED}"}}')
    card = kb.create_task(conn, title="Build box deploy", body=body)
    clean = kb.create_task(conn, title="Clean card", body=ENGLISH)
    kb.add_comment(conn, clean, "lane-a", f"also {FAKE_SECRET}")
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert f"pending {card}: card {card}: egress:secret_pattern:body" in step["stdout"], step
    assert re.search(rf"pending {clean}: comment \d+: egress:secret_pattern:comment", step["stdout"]), step
    assert FAKE_SECRET not in fake.sent_text() and "ghp_" not in fake.sent_text()
    assert FAKE_SECRET not in step["stdout"] + step["stderr"]          # the reason names the field, never the value
    assert len(fake.issues) == 1                                       # the clean card went; the secret card did not
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING                 # stays pending and visible
        assert kb.get_task(conn, card).body.endswith(body)              # the local card keeps its text


def test_p1_a_malformed_real_text_key_is_refused_like_any_extra_key_today(tmp_path, monkeypatch,
                                                                           all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text='{approved_ref: "not-a-message-id"}')
    kb.create_task(conn, title="alpha card", body=ENGLISH)
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 2 and "must be exactly namespace, team_id, workspace_id" in step["stderr"], step
    assert fake.requests == []


# --- P2: enrolment takes the active cards and their link closure only ------------------------------------------------

def _p2_board(tmp_path, monkeypatch):
    conn = _board(tmp_path, monkeypatch)
    active = [kb.create_task(conn, title=f"alpha card {n}", body="") for n in ("one", "two", "three")]
    linked = kb.create_task(conn, title="bravo card", body="")
    kb.link_tasks(conn, active[0], linked)
    excluded = [kb.create_task(conn, title=f"oscar record {n}", body="") for n in ("one", "two", "three", "four",
                                                                                   "five")]
    with kb.write_txn(conn):                                          # finished before the board was ever enrolled
        conn.executemany("UPDATE tasks SET status = 'done' WHERE id = ?", [(c,) for c in (linked, *excluded)])
    conn.close()
    return active, linked, excluded


def test_p2_enrolment_creates_issues_for_active_cards_and_their_links_only(tmp_path, monkeypatch,
                                                                           all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    active, linked, excluded = _p2_board(tmp_path, monkeypatch)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert "cards: included=4 excluded=5 (done=5)" in step["stdout"].splitlines(), step
    assert _ops(fake).count("IssueCreate") == 4 and len(fake.issues) == 4
    assert not any(c in fake.sent_text() or "oscar" in fake.sent_text() for c in excluded)
    with contextlib.closing(kb.connect()) as conn:
        assert {lo.card_state(conn, c) for c in (*active, linked, *excluded)} == {lo.CONFIRMED}

    n = len(fake.requests)                                            # a verb on an excluded card: local only
    step = cli("comment", excluded[0], "alpha bravo")
    assert step["exit"] == 0 and "linear:" not in step["stdout"] + step["stderr"], step
    assert fake.requests[n:] == []
    assert cli("linear-sync")["exit"] == 0 and not set(_ops(fake, n)) & set(MUTATING)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, excluded[0]) == lo.CONFIRMED       # never pending, never blocks a claim


def test_p2_reopen_includes_the_card_from_then_on_and_creates_its_issue_once(tmp_path, monkeypatch,
                                                                             all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _active, _linked, excluded = _p2_board(tmp_path, monkeypatch)
    assert cli("linear-sync")["exit"] == 0
    step = cli("reopen", excluded[0], "synthetic", "reason")
    assert step["exit"] == 0, step
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert "cards: included=5 excluded=4 (done=4)" in step["stdout"].splitlines(), step
    assert cli("linear-sync")["exit"] == 0                            # a second sync creates nothing more
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, excluded[0]) == lo.CONFIRMED
    creates = [v["input"]["title"] for op, v in fake.requests if op == "IssueCreate"]
    assert len(creates) == 5 and len(fake.issues) == 5 and creates.count("oscar record one") == 1
    assert excluded[0] in json.dumps(list(fake.issues.values()))      # its metadata record names the card
    assert not any(c in fake.sent_text() for c in excluded[1:])


def test_p2_a_card_created_after_enrolment_is_included(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _p2_board(tmp_path, monkeypatch)
    assert cli("linear-sync")["exit"] == 0
    step = cli("create", "charlie card", "--assignee", "lane-a")
    assert step["exit"] == 0, step
    assert len(fake.issues) == 5


def test_p2_an_active_set_above_the_card_cap_refuses_the_enrolment_visibly(tmp_path, monkeypatch,
                                                                            all_assignees_spawnable):
    from hermes_cli import kanban_mirror_egress as eg
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch)
    for n in range(eg.MAX_CARDS + 1):
        kb.create_task(conn, title=eg.synthetic_text(n, 3), body="")
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 2 and lo.REFUSE_TOO_LARGE in step["stderr"], step
    assert f"{eg.MAX_CARDS + 1} active card(s)" in step["stderr"], step
    assert not set(_ops(fake)) & set(MUTATING)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_settings(conn) is None                        # nothing enrolled: not truncated


# --- P3: linear-sync --dry-run ------------------------------------------------------------------------------------------

def _dump(conn) -> list:
    return [line for line in conn.iterdump()]


def test_p3_dry_run_requests_nothing_changes_nothing_and_counts_what_the_real_run_sends(tmp_path, monkeypatch,
                                                                                       all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    active, _linked, _excluded = _p2_board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, active[1], "lane-a", "alpha bravo")
        kb.add_comment(conn, active[1], "lane-a", "charlie delta")
        kb.add_comment(conn, active[2], "lane-a", ENGLISH)                 # refused: not synthetic
        refused = kb.create_task(conn, title="alpha card", body=ENGLISH)   # refused: not synthetic
        kb.link_tasks(conn, active[1], active[2])
        before = _dump(conn)
    step = cli("linear-sync", "--dry-run")
    assert step["exit"] == 3, step
    assert fake.requests == []                                         # not one request, mutating or not
    with contextlib.closing(kb.connect()) as conn:
        assert _dump(conn) == before                                   # nothing local a real run trips over
        assert lo.linear_settings(conn) is None
    out = step["stdout"]
    assert "cards: included=5 excluded=5 (done=5)" in out, out
    counts = dict(re.findall(r"(cards|comments|links)=(\d+)", out.split("dry run: would send ", 1)[1]))
    assert counts == {"cards": "4", "comments": "2", "links": "2"}, out
    assert f"refused {refused}: card {refused}: egress:field_unapproved:body" in out, out
    assert re.search(rf"refused {active[2]}: comment \d+: egress:field_unapproved:comment", out), out

    real = cli("linear-sync")
    assert real["exit"] == 3, real
    with contextlib.closing(kb.connect()) as conn:
        confirmed = dict(conn.execute("SELECT kind, COUNT(*) FROM kanban_linear_out_confirmed GROUP BY kind"))
    assert _ops(fake).count("IssueCreate") == int(counts["cards"])
    assert _ops(fake).count("CommentCreate") == int(counts["comments"])
    assert confirmed.get("link", 0) == int(counts["links"])
    assert f"pending {refused}: card {refused}: egress:field_unapproved:body" in real["stdout"], real
