"""t_bffe6909: every process shares one view of Linear's hourly request quota, nobody sleeps in a claim, and a reply that
another process already has is not asked for again. Offline: the fake provider only, synthetic boards."""
from __future__ import annotations

import contextlib
import json
import re
import stat
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_quota as lq, kanban_linear_transport as lt
from hermes_cli import kanban_mirror_egress as eg
from tests.hermes_cli import linear_fake as lf
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
PAUSED = "quota paused until "


@pytest.fixture
def clock(monkeypatch):
    clock = lf.Clock.install(monkeypatch)
    clock.slept = []
    monkeypatch.setitem(lt.LinearTransport.__init__.__kwdefaults__, "sleep",
                        lambda s: (clock.slept.append(s) if s else None, clock.sleep(s)))
    return clock


class Board:
    """A linear board whose every verb is a process of its own: it shares the files under ``cache`` and nothing else."""

    def __init__(self, tmp_path, monkeypatch, cards: int = 0) -> None:
        self.fake, self.minted, self.monkeypatch, real = lf.FakeLinear(), [], monkeypatch, lt.build

        def mint():
            self.minted.append(1)
            return f"token-{len(self.minted)}", 1e9
        self.door = lambda *a: self.fake.post(*a)
        monkeypatch.setattr(lt, "build", lambda e, **kw: real(e, post=self.door, token_source=self.source()))
        self.source = lambda: lt.CachedToken("client-synthetic", "secret-synthetic", mint)
        with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
            self.cards = [kb.create_task(conn, title=eg.synthetic_text(i, 3), body="", assignee="lane-a")
                          for i in range(cards)]
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + "        send: deferred\n", encoding="utf-8")

    def run(self, *argv: str) -> dict:
        """One process: ``cli``'s result, with the operations it sent as ``ops``."""
        self.monkeypatch.setattr(lt, "_MEMO", {})
        before = len(self.fake.http)
        return {**cli(*argv), "ops": self.fake.http[before:]}

    def create(self) -> str:
        step = self.run("create", eg.synthetic_text(900 + len(self.fake.http), 3), "--assignee", "lane-a", "--json")
        assert step["exit"] == 0 and not step["ops"], step
        return json.loads(step["stdout"])["id"]

    @property
    def quota(self) -> lq.Quota:
        return lq.Quota(self.source())

    def states(self) -> list:
        with contextlib.closing(kb.connect()) as conn:
            return [lo.card_state(conn, card) for card in self.cards]


@pytest.fixture
def linear(tmp_path, monkeypatch, clock, all_assignees_spawnable):
    board = Board(tmp_path, monkeypatch, cards=2)
    assert board.run("linear-sync")["exit"] == 0 and set(board.states()) == {lo.CONFIRMED}
    return board


# --- the shared file ------------------------------------------------------------------------------------------------

def test_the_last_reply_is_kept_for_every_process_and_refills_by_the_limit_it_names(linear, clock):
    linear.fake.hourly = 1800   # not the documented 5,000: the limit is whatever the header says
    linear.fake.drain(901)
    step = linear.run("linear-sync")
    path = linear.quota.file.path()
    assert path == kb.kanban_home() / "cache" / "linear-quota" / f"{linear.source().key[:32]}.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert (rec["limit"], rec["remaining"], rec["points_remaining"]) == (1800, 900, 1999838) and rec["read_at"] == lq.now()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and "client-synthetic" not in path.read_text(encoding="utf-8")
    assert step["stdout"].splitlines()[-1] == "quota: 900 of 1800 left"
    clock.sleep(600)
    assert linear.quota.left() == (1200, 1800)
    clock.sleep(3600)
    assert linear.quota.left() == (1800, 1800)


@pytest.mark.parametrize("content", [None, "{", "[]", '{"limit": 0, "remaining": 0, "read_at": 1}',
                                     '{"limit": "x", "remaining": null, "wait_until": "soon"}'])
def test_a_file_that_says_nothing_never_stops_a_request(linear, content):
    path = linear.quota.file.path()
    path.unlink()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert linear.quota.left() is None and linear.quota.wait_until(lq.SYNC_RESERVE) == 0.0
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and step["ops"] == ["Issues"], step


# --- a refusal of the whole request ---------------------------------------------------------------------------------

@pytest.mark.parametrize("headers,wait", [
    ({"x-ratelimit-requests-reset": "MS"}, 900),            # epoch milliseconds, as Linear sends it
    ({"x-ratelimit-requests-reset": "S"}, 900),             # epoch seconds
    ({"retry-after": "30", "x-ratelimit-requests-reset": "MS"}, 30),   # a Retry-After is the provider's own wait
    ({}, 60), ({"x-ratelimit-requests-reset": "PAST"}, 60), ({"x-ratelimit-requests-reset": "soon"}, 60),
    ({"x-ratelimit-requests-reset": "FAR"}, 3600),           # never past the hour the bucket takes to fill
])
def test_a_refusal_without_retry_after_waits_for_the_reset_linear_names(linear, clock, headers, wait):
    """Prism 90d08d3267f1: a reset 900 s ahead and no Retry-After was a 60 s pause, and a claim then sent again."""
    at = {"MS": str(int((lq.now() + 900) * 1000)), "S": str(int(lq.now() + 900)), "PAST": str(int(lq.now() - 5)),
          "FAR": str(int((lq.now() + 9000) * 1000))}
    linear.quota.file.path().unlink()
    until = linear.quota.refused({k: at.get(v, v) for k, v in headers.items()})
    assert round(until - lq.now()) == wait
    assert round(linear.quota.wait_until() - lq.now()) == wait   # what the next process reads


@pytest.mark.parametrize("first", ["claim", "linear-sync"])
def test_a_refused_request_is_not_slept_on_and_nobody_sends_until_the_wait_ends(linear, clock, first):
    linear.fake.drain(0)
    linear.fake.hourly, linear.fake.retry_after = 60, "120"
    linear.quota.file.path().unlink()   # nobody saw it coming
    verbs = {"claim": ("claim", linear.cards[0]), "linear-sync": ("linear-sync",)}
    until = lq.now() + 120
    steps = [linear.run(*verbs[first])]
    assert len(steps[0]["ops"]) == 1 and linear.fake.limited == 1
    assert json.loads(linear.quota.file.path().read_text(encoding="utf-8"))["wait_until"] == until   # linear-watch reads it
    clock.sleep(119)
    steps += [linear.run(*verb) for verb in verbs.values()]
    assert [step["ops"] for step in steps[1:]] == [[], []] and clock.slept == []
    for step in steps:
        if "cannot claim" in step["stderr"]:
            assert step["exit"] == 1 and re.search(r"linear_quota_paced until 2027-\d\d-\d\dT[\d:]+Z", step["stderr"]), step
        else:
            assert step["exit"] == 0 and PAUSED in step["stdout"] and "failed" not in step["stdout"], step
    clock.sleep(2)
    linear.fake.drain(50)
    assert linear.run(*verbs["claim"])["exit"] == 0
    assert linear.run("linear-sync")["ops"][0] == "Issues"


def test_the_dispatcher_goes_on_and_claims_a_paced_card_on_a_later_tick(linear, clock):
    def tick():
        linear.monkeypatch.setattr(lt, "_MEMO", {})
        spawned: list = []
        with contextlib.closing(kb.connect()) as conn:
            result = kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id), board="default")
        return result, spawned
    linear.quota.refused({"retry-after": "120"})
    result, spawned = tick()
    assert not spawned and set(result.claim_refusals) == set(linear.cards) and linear.fake.limited == 0
    assert all(why.startswith("linear_quota_paced (until 2027-") for why in result.claim_refusals.values()), result
    clock.sleep(121)
    assert sorted(tick()[1]) == sorted(linear.cards) and clock.slept == []


def test_a_new_card_that_could_not_be_sent_refuses_its_claim_with_the_time(linear):
    card = linear.create()
    linear.quota.refused({"retry-after": "30"})
    step = linear.run("claim", card)
    assert step["exit"] == 1 and step["ops"] == [] and "linear_quota_paced until 2027-" in step["stderr"], step


def test_a_claim_paced_while_it_restores_an_archived_issue_names_the_quota(linear, clock):
    card, real = linear.cards[0], linear.fake.post
    with contextlib.closing(kb.connect()) as conn:
        rid = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    linear.fake._IssueArchive({"id": lt.linear_id(rid[0])})

    def post(url, body, headers, timeout):
        if json.loads(body)["operationName"] == "IssueUnarchive" and linear.fake.left() > 0:
            linear.fake.drain(0)
            linear.fake.hourly, linear.fake.retry_after = 60, "120"
        return real(url, body, headers, timeout)
    linear.fake.post = post
    step = linear.run("claim", card)
    assert step["ops"][-1] == "IssueUnarchive" and clock.slept == [], step
    assert step["exit"] == 1 and "linear_quota_paced until 2027-" in step["stderr"], step


@pytest.mark.parametrize("named_by", ["header", "path"])
def test_the_limit_of_one_operation_pauses_nothing_else(linear, clock, named_by):
    """``X-RateLimit-Endpoint-Name``, or an error on one field: today's handling, the same request again after its Retry-After. A claim does not wait."""
    real, refuse = linear.fake.post, ["IssueNativeObservation", "Issues"]

    def post(url, body, headers, timeout):
        op = json.loads(body)["operationName"]
        status, more, raw = real(url, body, headers, timeout)
        if op not in refuse:
            return status, more, raw
        refuse.remove(op)
        error = {"message": "slow", **({"path": ["issue"]} if named_by == "path" else {})}
        name = {"x-ratelimit-endpoint-name": op} if named_by == "header" else {}
        return 429, {**more, "retry-after": "7", **name}, json.dumps({"errors": [error]}).encode()
    linear.fake.post = post
    step = linear.run("claim", linear.cards[0])
    assert step["exit"] == 1 and "linear_native_unknown" in step["stderr"] and clock.slept == [], step
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and step["ops"] == ["Issues", "Issues"] and clock.slept == [7.0], step
    assert linear.quota.wait_until() == 0.0


@pytest.mark.parametrize("verb", ["claim", "claim of a new card", "comment"])
def test_a_claim_or_a_verb_does_not_sleep_on_the_limit_of_the_viewer_lookup(linear, clock, verb):
    """The first request of a process whose token has no kept viewer reply is made while the transport is built."""
    card = linear.create() if verb == "claim of a new card" else linear.cards[0]
    if verb == "comment":   # sent inline, not deferred
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8").replace("        send: deferred\n", ""), encoding="utf-8")
    linear.source().invalidate("token-1")
    real = linear.fake.post

    def post(url, body, headers, timeout):
        status, more, raw = real(url, body, headers, timeout)
        if json.loads(body)["operationName"] != "Viewer":
            return status, more, raw
        return 429, {**more, "retry-after": "120", "x-ratelimit-endpoint-name": "Viewer"}, b'{"errors": [{"message": "slow"}]}'
    linear.fake.post = post
    step = linear.run(*(("comment", card, eg.synthetic_text(50, 3)) if verb == "comment" else ("claim", card)))
    assert step["ops"] == ["Viewer"] and clock.slept == [], step
    assert step["exit"] == (0 if verb == "comment" else 1), step


# --- backing off before a refusal -----------------------------------------------------------------------------------

def test_a_first_enrolment_leaves_its_reserve_and_later_syncs_finish_it(
        tmp_path, monkeypatch, clock, all_assignees_spawnable):
    monkeypatch.setattr(lt, "BATCH", 2)
    linear = Board(tmp_path, monkeypatch, cards=12)
    linear.fake.hourly = 200
    linear.fake.drain(95)
    low, steps = [], []
    for _ in range(40):
        steps.append(linear.run("linear-sync"))
        low.append(linear.fake.left())
        if set(linear.states()) == {lo.CONFIRMED}:
            break
        clock.sleep(60)
    assert set(linear.states()) == {lo.CONFIRMED} and len(steps) > 2, steps
    assert min(low) >= lq.ENROL_RESERVE * 200 and linear.fake.limited == 0 and clock.slept == [], low
    assert re.search(r"quota: \d+ card\(s\) wait for a later run", steps[0]["stdout"]), steps[0]
    titles = sorted(issue["title"] for issue in linear.fake.issues.values())
    assert titles == sorted(eg.synthetic_text(i, 3) for i in range(12))   # nothing lost, nothing doubled


def test_a_sync_pauses_below_ten_percent_and_a_claim_goes_on(linear, clock):
    linear.fake.drain(400)
    linear.run("claim", linear.cards[0])   # its reply says what is left
    linear.create()
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and step["ops"] == [] and PAUSED in step["stdout"], step
    assert step["stdout"].splitlines()[-1] == "quota: 399 of 5000 left"
    assert linear.run("claim", linear.cards[1])["exit"] == 0
    clock.sleep(120)   # 83 a minute
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and "WriteBatch" in step["ops"] and PAUSED not in step["stdout"], step


def test_only_a_pause_of_ten_minutes_fails_the_sync(linear, clock):
    """kanban-linear-sync-tick.py pages after three runs that exit 3 with a ``poll: failed`` line."""
    linear.quota.refused({"retry-after": "599"})
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and "poll: failed" not in step["stdout"], step
    clock.sleep(300)
    linear.quota.refused({"retry-after": "500"})   # refused again: 800 s after the first run that could not send
    step = linear.run("linear-sync")
    assert step["exit"] == 3 and re.search(rf"^poll: failed: {PAUSED}2027-", step["stdout"], re.MULTILINE), step
    clock.sleep(501)
    assert linear.run("linear-sync")["exit"] == 0
    linear.quota.refused({"retry-after": "599"})   # a new pause counts from its own start
    assert linear.run("linear-sync")["exit"] == 0
    clock.sleep(600)
    linear.quota.refused({"retry-after": "3000"})
    assert linear.run("linear-sync")["exit"] == 3


@pytest.mark.parametrize("viewer", ["kept", "cold"])
@pytest.mark.parametrize("flag", ["--checkpoint-bootstrap", "--attribution-upgrade"])
def test_a_maintenance_run_that_a_short_pause_stopped_is_a_failure(linear, flag, viewer):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "        recovery_checkpoint: true\n" + ATTR, encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, linear.cards[0], "lane-a", eg.synthetic_text(60, 3))
    linear.run("linear-sync")
    if viewer == "cold":
        linear.source().invalidate("token-1")
    linear.quota.refused({"retry-after": "120"})
    step = linear.run("linear-sync", flag)
    assert step["exit"] == 3 and step["ops"] == [], step
    assert linear.run("linear-sync")["exit"] == 0   # the ordinary tick goes on later


# --- replies another process has ------------------------------------------------------------------------------------

def test_a_tick_costs_one_request_and_a_claim_one_or_four(linear):
    assert linear.run("linear-sync")["ops"] == ["Issues"]
    assert linear.run("claim", linear.cards[0])["ops"] == ["IssueNativeObservation"]
    step = linear.run("claim", linear.create())
    assert step["exit"] == 0 and step["ops"] == ["ReadBatch", "WriteBatch", "ReadBatch", "IssueNativeObservation"], step
    assert linear.minted == [1] and linear.fake.http.count("Viewer") == 1


def test_a_person_is_heard_on_a_card_full_of_our_comments_and_ours_are_not_read_again(linear):
    linear.fake.comment_page = 5
    card = linear.cards[0]
    with contextlib.closing(kb.connect()) as conn:
        for i in range(30):
            kb.add_comment(conn, card, "lane-a", eg.synthetic_text(100 + i, 5))
    linear.run("linear-sync")
    assert linear.run("linear-sync")["ops"] == ["Issues"]
    with contextlib.closing(kb.connect()) as conn:
        rid = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    issue = lt.linear_id(rid[0])
    for i in range(7):   # more than one page of theirs
        linear.fake.person_comment(issue, f"theirs-{i}", f"theirs {i}")
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and step["ops"][:2] == ["Issues", "Comments"], step
    with contextlib.closing(kb.connect()) as conn:
        bodies = [c.body for c in kb.list_comments(conn, card)]
    assert sorted(b for b in bodies if b.startswith("theirs")) == [f"theirs {i}" for i in range(7)]
    assert len(bodies) == 37


def test_an_auth_failure_drops_the_viewer_reply_with_its_token(linear):
    real = linear.fake.post

    def post(url, body, headers, timeout):
        if headers["Authorization"] == "Bearer token-1":
            linear.fake.http.append(json.loads(body)["operationName"])
            return 401, {}, b"{}"
        return real(url, body, headers, timeout)
    linear.fake.post = post
    assert linear.run("linear-sync")["exit"] == 3 and not linear.source().path().exists()
    step = linear.run("linear-sync")
    assert step["exit"] == 0 and step["ops"] == ["Viewer", "Issues"] and linear.minted == [1, 1], step


def test_a_kept_viewer_reply_of_another_workspace_still_stops_every_write(linear):
    source = linear.source()
    kept = source.viewer(source())
    kept["viewer"]["organization"]["id"] = "org-elsewhere"
    source.keep_viewer(source(), kept)
    linear.create()
    step = linear.run("linear-sync")
    assert step["exit"] == 2 and step["ops"] == [], step


def test_the_workflow_states_of_the_last_tick_serve_a_claim_for_five_minutes(linear, clock):
    linear.run("linear-sync")
    clock.sleep(lq.STATES_KEPT_S - 1)
    assert "Team" not in linear.run("claim", linear.create())["ops"]
    clock.sleep(2)
    assert "Team" in linear.run("claim", linear.create())["ops"]
