"""Card-event helpers that run on a pool host, the gateway's side (t_3357eb3d): one outcome per event, whatever ends the
helper, the gateway or the card's state in between. The helper's process is a real one; what it does is the test's."""
from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import textwrap

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_pool as pool
from gateway.kanban_wake_disposition import AUTO, Disposition
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_helper_record as rec
from tests.gateway.test_kanban_boomerang_wake_dispatch import CHAT, _card, _claims, _sub, env  # noqa: F401
from tests.waiting import async_wait_until

pytestmark = pytest.mark.platforms("posix")
REAL_RUN_ENTRY = ah.run_entry
TRAIN = {"by": "card-mechanical-wake", "source": "main-train", "episode": "main-train-owner:o/r#1:a:b", "text": "red"}

HELPER = """
import json, sys, time
from pathlib import Path
from hermes_cli.kanban_helper_record import ask
path = Path(sys.argv[1]); req = json.loads(path.read_text())
at = dict(task_id=req["task_id"])
card = ask("state", req["board"], **at)
nonce = req["goal"].split("verdict_nonce: ")[1].split()[0]
def verdict(action="surface", summary="read it"):
    return ("Delegation ID " + req["delegation_id"] + "\\n<<<BOOMERANG-VERDICT nonce=" + nonce + ">>>\\n"
            + json.dumps({"action": action, "evidence": ["x -> y"], "summary": summary}) + "\\n<<<END-VERDICT>>>")
def write(**record):
    return ask("write", req["board"], event_id=req["event_id"], grant=req["grant"],
               record={"delegation_id": req["delegation_id"], "host": "pool-1", **record}, **at)
def answer(action="surface", summary="read it"):
    return write(ok=True, final=verdict(action, summary), **{k: card[k] for k in ("as_of", "status", "pr", "head")})
def wait(name):
    while not (path.parent / name).exists():
        time.sleep(0.02)
"""


@pytest.fixture
def rig(env, tmp_path, monkeypatch):  # noqa: F811
    """The dispatcher with the real ``run_entry`` and ``_alive``; ``helper(script)`` says what the process does."""
    monkeypatch.setattr(ah, "run_entry", REAL_RUN_ENTRY)
    monkeypatch.setattr(ah, "_alive", lambda key: (t := ah._INFLIGHT.get(key)) is not None and not t.done())
    monkeypatch.setattr(pool, "LOOK_SECONDS", 0.02)
    monkeypatch.delenv("INVOCATION_ID", raising=False)      # under systemd a start goes through a scope's wrapper
    cfg = {"placement": {"main_train": "pool"}, "pool_profile": "default"}
    monkeypatch.setattr("gateway.kanban_wake_child_route.wake_child_cfg", lambda *_a: cfg)
    monkeypatch.setattr(pool, "_routes", lambda *_a: [{"provider": "p", "model": "m"}])

    class Runner(type(env["runner"])):
        @staticmethod
        def _async_profile_scope_for_source(_source):
            return contextlib.AsyncExitStack()
    env["runner"].__class__ = Runner

    def helper(script):
        path = tmp_path / "helper.py"
        path.write_text(HELPER + textwrap.dedent(script), encoding="utf-8")
        monkeypatch.setattr(pool, "argv", lambda request: [sys.executable, str(path), str(request)])
    env.update(helper=helper, cfg=cfg, mp=monkeypatch, files=ah.state_path().parent / "kanban-helpers")
    return env


def _event(tid, payload=None):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "mechanical_wake", TRAIN if payload is None else payload)
        return conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]


async def _dispatch(rig, tid, eid):
    return await ah.dispatch(rig["runner"], board=None, task={"id": tid, "title": "t"}, event_id=eid, kind="mechanical_wake",
                             event_ts=1.0, disposition=Disposition(AUTO, "fork", 4, "mechanical_wake"),
                             wake_text="MAIN IS RED", home_sid=rig["group"].session_id,
                             route={"platform": "discord", "chat_id": CHAT, "thread_id": ""}, path="notifier")


async def _settle():
    await asyncio.gather(*ah._INFLIGHT.values())


def _start(rig):
    tid = _card(rig)
    _sub(tid)
    return tid, _event(tid)


def _turns(rig):
    return [e.text for e in rig["adapter"].handled]


def _claim():
    (claim,) = _claims().values()
    return claim


def _go(rig, script):
    rig["helper"](script)
    tid, eid = _start(rig)

    async def go():
        assert await _dispatch(rig, tid, eid)
        await _settle()
    asyncio.run(go())
    return tid


def test_an_answer_reaches_the_chat_once_and_leaves_no_files(rig):
    _go(rig, "answer()")
    assert _claim()["outcome"] == "surfaced"
    (turn,) = _turns(rig)
    assert "read it" in turn and "MAIN IS RED" in turn and "pool pool-1" in turn
    assert not list(rig["files"].iterdir())


def test_the_answer_is_applied_by_the_executor_once(rig):
    tid = _go(rig, "answer('acknowledge', 'nothing to do')")
    assert _claim()["outcome"] == "acknowledge"
    with kb.connect_closing() as conn:
        kinds = [e.kind for e in kb.list_events(conn, tid)]
    assert kinds.count(ah.RECEIPT_KIND) == kinds.count(rec.KIND) == kinds.count(rec.GRANT) == 1


def test_a_token_in_an_answer_is_masked_on_the_card_and_the_answer_still_applies(rig):
    token = "ghp_" + "a1B2" * 9
    tid = _go(rig, f"answer('acknowledge', 'found {token}')")
    assert _claim()["outcome"] == "acknowledge"
    with kb.connect_closing() as conn:
        assert token not in str([e.payload for e in kb.list_events(conn, tid)])


def test_a_plain_verdict_is_stored_as_the_helper_said_it(rig):
    tid = _go(rig, "answer('acknowledge', 'nothing to do'); (path.parent.parent / 'said').write_text(verdict('acknowledge', 'nothing to do'))")
    with kb.connect_closing() as conn:
        (stored,) = [e.payload["final"] for e in kb.list_events(conn, tid) if e.kind == rec.KIND]
    assert stored == (rig["files"].parent / "said").read_text()


@pytest.mark.parametrize("script, why", [
    ("write(ok=False, why='no host was free within 60 s')", "no host was free within 60 s"),
    ("raise SystemExit(1)", "its process ended without a word"),
    ("write(ok=True, final='I forgot the block', as_of=card['as_of'], status=card['status'], pr=None, head=None)",
     "no verdict block"),
])
def test_no_answer_sends_the_event_as_it_is_with_the_reason(rig, script, why):
    _go(rig, script)
    (turn,) = _turns(rig)
    assert "no helper answer: " in turn and why in turn and "MAIN IS RED" in turn
    assert _claim()["state"] == "terminal"


def test_a_killed_helper_sends_the_event_once(rig):
    rig["helper"]("wait('never')")
    tid, eid = _start(rig)

    async def go():
        await _dispatch(rig, tid, eid)
        entry = _claim()
        await async_wait_until(lambda: pool._at_work(entry))
        os.kill(pool._at_work(entry), signal.SIGKILL)
        await _settle()
    asyncio.run(go())
    (turn,) = _turns(rig)
    assert "its process ended without a word" in turn


def test_a_start_that_was_cut_before_it_began_is_made_by_the_next_gateway(rig):
    """The claim says ``running`` before the helper is started: without its request file none ever was."""
    rig["helper"]("answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)
    real = pool._start

    def cut(*_a):
        raise asyncio.CancelledError
    rig["mp"].setattr(pool, "_start", cut)

    async def go():
        await _dispatch(rig, tid, eid)
        await asyncio.gather(*ah._INFLIGHT.values(), return_exceptions=True)
        assert _claim()["state"] == "running" and not _turns(rig)
        rig["mp"].setattr(pool, "_start", real)
        await ah.reconcile(rig["runner"])
        await _settle()
    asyncio.run(go())
    assert _claim()["outcome"] == "acknowledge"


def test_a_second_start_of_one_claim_leaves_the_helper_at_work_its_grant(rig):
    """It minted a newer grant before it found the lock taken, and the answer of the helper at work was then refused
    (77db510ac1b4)."""
    rig["helper"]("wait('go'); answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)

    async def go():
        await _dispatch(rig, tid, eid)
        entry = _claim()
        await async_wait_until(lambda: pool._at_work(entry))
        with contextlib.suppress(OSError):
            pool._start(entry, ah.BoomerangWakeState(), None)
        (rig["files"] / "go").touch()
        await _settle()
    asyncio.run(go())
    assert _claim()["outcome"] == "acknowledge"
    with kb.connect_closing() as conn:
        assert [e.kind for e in kb.list_events(conn, tid)].count(rec.GRANT) == 1


def test_a_start_that_finds_another_ones_helper_waits_for_its_answer(rig):
    """Both looked before either had started one. The later one closed the event with \"could not be started\"."""
    rig["helper"]("wait('go'); answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)
    real = pool._start

    def twice(*args):
        real(*args)
        (rig["files"] / "go").touch()
        real(*args)
    rig["mp"].setattr(pool, "_start", twice)

    async def go():
        await _dispatch(rig, tid, eid)
        await _settle()
    asyncio.run(go())
    assert _claim()["outcome"] == "acknowledge"


def test_a_helper_that_cannot_be_started_says_why_and_leaves_no_files(rig):
    rig["helper"]("")
    rig["mp"].setattr(pool, "argv", lambda _request: ["/no/such/python"])
    tid, eid = _start(rig)

    async def go():
        await _dispatch(rig, tid, eid)
        await _settle()
    asyncio.run(go())
    (turn,) = _turns(rig)
    assert "no helper answer: it could not be started (FileNotFoundError" in turn and "MAIN IS RED" in turn
    assert not list(rig["files"].iterdir())


@pytest.mark.parametrize("script, row", [
    ("card.update(started_at=5.0, model_calls=2, routes=['p/m', 'q/n']); write(ok=True, final=verdict(), **card)",
     {"child_ran": True, "child_mode": "fresh", "child_started_at": 5.0, "child_route": "q/n", "fallback": ["p/m", "q/n"]}),
    ("write(ok=False, why='the card could not be read', started_at=5.0, model_calls=0, routes=[])",
     {"child_ran": False, "child_mode": None, "child_route": None}),
    ("path.with_suffix('.at').write_text(json.dumps({'host': 'pool-1', 'started_at': 5.0})); raise SystemExit(1)",
     {"child_ran": True, "child_started_at": 5.0, "child_route": None}),
])
def test_the_ledger_row_says_what_ran(rig, script, row):
    _go(rig, script)
    claim = _claim()
    assert {k: claim[k] for k in row} == row
    assert claim["reason"] not in ("", ah.wake_queue.NO_REASON) and claim["queued_at"] is None


def test_the_helper_gets_its_own_profiles_home_not_the_chats(rig, tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    helper, chat = tmp_path / "profiles" / "helper", tmp_path / "profiles" / "chat"
    helper.mkdir(parents=True)
    chat.mkdir()
    token = set_hermes_home_override(str(chat))
    try:
        env = pool._env("helper", str(helper))
    finally:
        reset_hermes_home_override(token)
    assert env["HERMES_HOME"] == str(helper) and env["HERMES_PROFILE"] == "helper"
    assert not [k for k, v in env.items() if str(chat) in v]


def _comment(tid, author, body="I took this one"):
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, author, body)


def _chat_of_another_profile(rig, home):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    class Runner(type(rig["runner"])):
        @staticmethod
        @contextlib.asynccontextmanager
        async def _async_profile_scope_for_source(_source):
            token = set_hermes_home_override(str(home))
            try:
                yield
            finally:
                reset_hermes_home_override(token)
    rig["runner"].__class__ = Runner


def test_both_settings_are_the_gateways_own_also_for_a_chat_of_another_profile(rig, tmp_path):
    from hermes_constants import get_hermes_home_override
    own = {"placement": {"main_train": "pool"}, "pool_profile": "default"}
    rig["mp"].setattr("gateway.kanban_wake_child_route.wake_child_cfg", lambda *_a: {} if get_hermes_home_override() else own)

    _chat_of_another_profile(rig, ah.state_path().parents[1])
    _go(rig, "answer('acknowledge', 'nothing to do')")
    assert _claim()["outcome"] == "acknowledge"


def test_an_owners_release_line_does_not_drop_a_wake_that_got_no_answer(rig):
    rig["helper"]("(path.parent / 'read').touch(); wait('go'); write(ok=False, why='lost')")
    tid, eid = _start(rig)
    with kb.connect_closing() as conn:
        owner = kb.get_task(conn, tid).assignee

    async def go():
        await _dispatch(rig, tid, eid)
        await async_wait_until(lambda: (rig["files"] / "read").exists())
        _comment(tid, owner, "release: deployed")
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE task_comments SET created_at = created_at + 60 WHERE task_id = ?", (tid,))
        (rig["files"] / "go").touch()
        await _settle()
    asyncio.run(go())
    (turn,) = _turns(rig)
    assert "no helper answer: lost" in turn and "MAIN IS RED" in turn


@pytest.mark.parametrize("change, moved", [
    (lambda tid: _comment(tid, "alice"), True),
    (lambda tid: _event(tid, {"by": "other"}), False),
])
def test_a_card_that_moved_mid_run(rig, change, moved):
    """Only what matters moves it: a person's comment does, another mechanical line does not."""
    rig["helper"]("(path.parent / 'read').touch(); wait('go'); answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)

    async def go():
        await _dispatch(rig, tid, eid)
        await async_wait_until(lambda: (rig["files"] / "read").exists())
        change(tid)
        (rig["files"] / "go").touch()
        await _settle()
    asyncio.run(go())
    claim = _claim()
    if moved:
        (turn,) = _turns(rig)
        assert "card moved since" in turn and "nothing to do" in turn and claim["outcome"] == pool.MOVED
    else:
        assert claim["outcome"] == "acknowledge"
    with kb.connect_closing() as conn:
        assert ah._receipt_exists(conn, tid, claim["delegation_id"]) is not moved


@pytest.mark.parametrize("then, now, why", [
    ("a1", "a1", None), ("a1", "b2", "card moved since"), (None, "b2", "PR head could not be read"),
    ("a1", None, "PR head could not be read"), (None, None, "PR head could not be read")])
def test_a_pr_head_nobody_could_read_is_not_called_a_move(rig, then, now, why):
    """The helper reads the card in its own process, without GitHub; this side's answer is the test's."""
    rig["mp"].setattr(ah, "_pr_and_head", lambda *_a: ("https://github.com/o/r/pull/1", now))
    tid = _go(rig, f"card.update(pr='https://github.com/o/r/pull/1', head={then!r}); answer('acknowledge', 'nothing to do')")
    claim = _claim()
    if why is None:
        assert claim["outcome"] == "acknowledge" and not _turns(rig)
        return
    (turn,) = _turns(rig)
    assert f"acknowledge not applied, {why}" in turn and "MAIN IS RED" in turn and claim["reason"] == why
    with kb.connect_closing() as conn:
        assert not ah._receipt_exists(conn, tid, claim["delegation_id"])


@pytest.mark.parametrize("ends", ["before the next gateway looks", "while the next gateway waits"])
def test_a_gateway_restart_mid_run_loses_nothing_and_applies_once(rig, ends):
    rig["helper"]("wait('go'); answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)
    go = lambda: (rig["files"] / "go").touch()  # noqa: E731

    async def first():
        await _dispatch(rig, tid, eid)
        await async_wait_until(lambda: pool._at_work(_claim()))
        for task in ah._INFLIGHT.values():      # the gateway dies: nothing of it runs on
            task.cancel()
        await asyncio.gather(*ah._INFLIGHT.values(), return_exceptions=True)
    asyncio.run(first())
    ah._INFLIGHT.clear()
    pid = pool._at_work(_claim())
    assert pid and _claim()["state"] == "running"

    async def second():
        if ends.startswith("before"):
            go()
            await async_wait_until(lambda: not pool._at_work(_claim()))
        await ah.reconcile(rig["runner"])
        await ah.reconcile(rig["runner"])       # a second tick beside the first's task
        go()
        await _settle()
        await ah.reconcile(rig["runner"])
    asyncio.run(second())
    assert _claim()["outcome"] == "acknowledge"
    with kb.connect_closing() as conn:
        assert [e.kind for e in kb.list_events(conn, tid)].count(ah.RECEIPT_KIND) == 1


def test_two_gateways_past_the_same_check_apply_one_answer_once(rig):
    """t_c8e96ae5: the other gateway's whole write lands after this one looked for a receipt and before it writes."""
    real = ah._write_action

    def late(kb_, conn, entry, verdict):
        with kb.connect_closing() as other:
            real(kb_, other, entry, verdict)
        return real(kb_, conn, entry, verdict)
    rig["mp"].setattr(ah, "_write_action", late)
    tid = _go(rig, "answer('acknowledge', 'nothing to do')")
    with kb.connect_closing() as conn:
        assert [e.kind for e in kb.list_events(conn, tid)].count(ah.RECEIPT_KIND) == 1
        assert [c.author for c in kb.list_comments(conn, tid)].count(ah.AUTHOR) == 1
    assert _claim()["outcome"] == "acknowledge" and not _turns(rig)


@pytest.mark.parametrize("other_profile", [False, True])
def test_the_files_of_a_gateway_killed_after_the_outcome_go_on_the_next_tick(rig, tmp_path, other_profile):
    """t_c8e96ae5: and those of a helper that works on stay, whatever profile the chat has."""
    if other_profile:
        _chat_of_another_profile(rig, tmp_path / "profiles" / "chat")
    settled = pool._settled
    rig["mp"].setattr(pool, "_settled", lambda _entry: None)        # killed right before it
    _go(rig, "answer('acknowledge', 'nothing to do')")
    done = _claim()["delegation_id"]
    assert {p.name for p in rig["files"].iterdir()} == {f"{done}{s}" for s in (".json", ".lock", ".log")}
    rig["mp"].setattr(pool, "_settled", settled)
    rig["helper"]("wait('go'); answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)

    async def go():
        await _dispatch(rig, tid, eid)
        (works,) = [c for c in _claims().values() if c["delegation_id"] != done]
        await async_wait_until(lambda: pool._at_work(works))
        await ah.reconcile(rig["runner"])
        assert {p.stem for p in rig["files"].iterdir()} == {works["delegation_id"]}
        (rig["files"] / "go").touch()
        await _settle()
    asyncio.run(go())
    assert [p.name for p in rig["files"].iterdir()] == ["go"]


def test_an_unread_board_keeps_the_claim_for_the_next_tick(rig):
    rig["helper"]("answer('acknowledge', 'nothing to do')")
    tid, eid = _start(rig)
    real = rec.ask

    def away(op, *a, **kw):
        if op == "read":
            raise RuntimeError("the board is moving")
        return real(op, *a, **kw)

    async def go():
        rig["mp"].setattr(rec, "ask", away)
        await _dispatch(rig, tid, eid)
        await _settle()
        assert _claim()["state"] != "terminal" and not _turns(rig)
        rig["mp"].setattr(rec, "ask", real)
        await ah.reconcile(rig["runner"])
        await _settle()
    asyncio.run(go())
    assert _claim()["outcome"] == "acknowledge"


@pytest.mark.parametrize("placement, payload", [
    ({}, TRAIN), (None, TRAIN), ({"main_train": "studio"}, TRAIN), ({"main_train": "yes"}, TRAIN),
    ({"review_deadman": "pool"}, TRAIN), ({"main_train": "pool"}, {"by": "card-mechanical-wake", "source": "ci"}),
])
def test_every_other_type_and_setting_is_todays_path(rig, placement, payload):
    """The claim has no new field and the wake goes through the queue to ``run_entry``."""
    rig["cfg"]["placement"] = placement
    seen = []

    async def queued(_runner, entry, _state, _run):
        seen.append(entry)
    rig["mp"].setattr(ah.wake_queue, "run_queued", queued)
    tid = _card(rig)
    eid = _event(tid, payload)
    asyncio.run(_dispatch(rig, tid, eid))
    (entry,) = seen
    assert "runs_on" not in entry and "event_type" not in entry


@pytest.mark.parametrize("own, boxed", [(pool.OWN_TEXT, False), (frozenset(), True)])
def test_a_helper_keeps_the_hosts_login_only_for_text_of_our_own_ci(rig, own, boxed):
    rig["mp"].setattr(pool, "OWN_TEXT", own)
    _go(rig, "write(ok=False, why=str(req['boxed']))")
    (turn,) = _turns(rig)
    assert f"no helper answer: {boxed}" in turn


def test_on_studio_the_board_is_not_asked_for_the_type(rig):
    rig["cfg"]["placement"] = {"main_train": "studio"}
    rig["mp"].setattr(rec, "ask", lambda *_a, **_k: pytest.fail("asked"))
    assert pool.claim_fields(None, "t_1", 1, "mechanical_wake") == {}


def test_the_helpers_model_is_never_a_flagship(rig, monkeypatch):
    monkeypatch.undo()
    from gateway import kanban_wake_child_route as wcr
    monkeypatch.setattr(wcr, "wake_child_cfg", lambda *_a: {"model": "fable"})
    monkeypatch.setattr(wcr, "resolve_route", lambda v, *_a, **_k: {"provider": "p", "model": v})
    monkeypatch.setattr(wcr, "fallback_chain", lambda *_a, **_k: [{"provider": "q", "model": "opus"}])
    monkeypatch.setattr("hermes_cli.model_policy.flagship_model_match", lambda m, _c: m == "fable")
    assert pool._routes({"task_id": "t_1"}, None) == [{"provider": "q", "model": "opus"}]


def test_one_record_per_event_and_what_matters(rig):
    tid, eid = _start(rig)
    at = dict(task_id=tid, event_id=eid)
    grant = rec.ask("mint", None, **at, seconds=60)
    assert rec.ask("write", None, **at, grant=grant, record={"ok": True, "final": "a" * (rec.FINAL_MAX + 9)})
    assert not rec.ask("write", None, **at, grant=grant, record={"ok": False})
    assert len(rec.ask("read", None, task_id=tid, event_id=eid)["final"]) == rec.FINAL_MAX

    def newest(*kinds):
        with kb.connect_closing() as conn:
            for kind in kinds:
                with kb.write_txn(conn):
                    kb._append_event(conn, tid, kind, {})
        return rec.ask("state", None, task_id=tid)["as_of"]
    at = newest()
    assert newest("heartbeat", "allocation_wait", "placement_reroute", rec.KIND, rec.GRANT) == at
    for kind in ("changes_requested", "blocked", "completed"):
        assert newest(kind) > at
        at = newest()
