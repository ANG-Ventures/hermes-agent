"""Linear backend W5 (t_87c7b92b): ``linear-unenrol`` and ``linear-release``, and two multi-process proofs.

Offline: Linear is W1's recorded GraphQL fake (``FakeLinear``); for the process proofs it lives in a JSON file under
a file lock so separate OS processes share one store. Synthetic boards and text in ``tmp_path``; no network, no
credentials (``kanban_linear_transport.build`` is wrapped to inject the fake ``post`` and a synthetic token).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_transport import NS, FakeLinear, _cli_board, _rid

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
REPO = Path(__file__).resolve().parents[2]


def _inject(monkeypatch, fake) -> None:
    """Every transport the CLI builds (linear-sync, the gate, the two new verbs) talks to ``fake``."""
    real = lt.build
    monkeypatch.setattr(lt, "build", lambda e, *, board=None, **kw: real(
        e, post=fake.post, token_source=lambda: "token-synthetic", board=board))
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))


def cli(*argv: str) -> dict:
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(["--board", "default", *argv]))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return {"exit": rc, "stdout": out.getvalue(), "stderr": err.getvalue()}


def _tables(conn) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _conflicted_card(tmp_path, monkeypatch, fake) -> tuple[str, str]:
    """A confirmed card, then a person's edit in Linear and a local edit: the next sync holds it (person_edit)."""
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    conn.close()
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", card)
    fake.person_edit(iid, description="synthetic person text")
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, card, body="synthetic record green")
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"{lo.CONFLICT} {card}" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFLICT
    return card, iid


# --- 1. linear-unenrol ------------------------------------------------------------------------------------------------

def test_unenrol_polls_then_archives_and_says_what_to_remove(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    kb.create_task(conn, title="alpha card", body="")
    conn.close()
    assert cli("linear-sync")["exit"] == 0
    fake.requests.clear()
    step = cli("linear-unenrol")
    assert step["exit"] == 0, step
    assert [op for op in fake.ops() if op == "Issues"], fake.ops()       # one inbound poll ran first
    assert step["stdout"].splitlines()[0].startswith("poll: pages=1 ")
    assert "archived: kanban_capture_unenrolled_" in step["stdout"]
    assert "archived: kanban_linear_out_unenrolled_" in step["stdout"]
    assert ("board default now runs on SQLite only; remove kanban.backend.boards.default from the owner config, "
            "or the next linear-sync enrols it again") in step["stdout"]
    assert "linear:" not in step["stdout"] + step["stderr"], step       # the wrapper has nothing left to flush
    with contextlib.closing(kb.connect()) as conn:
        assert "kanban_capture_meta" not in _tables(conn) and "kanban_linear_out_meta" not in _tables(conn)
        assert lo.linear_settings(conn) is None
        kb.create_task(conn, title="after unenrol", body="")            # verbs run as on a never-enrolled board


@pytest.mark.parametrize("note", ["synthetic fixture note", "Customer invoice 4411 overdue"])
def test_unenrol_retires_the_inbound_cursor_so_a_re_enrol_syncs(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                 note):
    """Prism be7a3354b85e: sync, unenrol, sync again with the config entry still there. The old
    ``linear_in_state`` (old enrollment id) must not refuse the fresh enrollment's poll. Prism 83bb8fd9f366: the
    re-enrol snapshot must not send the imported comment back (in or outside the outbound vocabulary)."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="")
    conn.close()
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", card)
        first = conn.execute("SELECT enrollment_id FROM linear_in_state").fetchone()[0]
    fake.person_comment(iid, "c-synthetic-1", note)
    assert cli("linear-sync")["exit"] == 0

    def imported() -> int:
        with contextlib.closing(kb.connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM task_comments WHERE body LIKE ?",
                                (f"%{note}%",)).fetchone()[0]
    assert imported() == 1
    step = cli("linear-unenrol")
    assert step["exit"] == 0, step
    assert f"archived: kanban_linear_in_unenrolled_{first}_state" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert "linear_in_state" not in _tables(conn)
        assert {"linear_in_watermarks", "linear_in_comments"} <= _tables(conn)   # dedupe bookkeeping kept
    fake.requests.clear()
    step = cli("linear-sync")                                               # config entry still present: re-enrols
    assert step["exit"] == 0, step
    assert "Issues" in fake.ops(), fake.ops()                               # the new enrollment polls inbound
    assert "CommentCreate" not in fake.ops(), fake.ops()                    # the imported comment is not sent back
    assert len(fake.comments) == 1
    assert list(fake.issues) == [iid]                                       # the card keeps its Linear issue
    assert "IssueCreate" not in fake.ops(), fake.ops()
    with contextlib.closing(kb.connect()) as conn:
        second = conn.execute("SELECT enrollment_id FROM linear_in_state").fetchone()[0]
        assert _rid(conn, "card", card) == iid
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert second != first
    assert imported() == 1                                                  # not imported twice
    with contextlib.closing(kb.connect()) as conn:                          # a comment made after the re-enrol
        kb.add_comment(conn, card, "agent", "synthetic fixture note two")
    assert cli("linear-sync")["exit"] == 0
    assert list(fake.issues) == [iid] and len(fake.comments) == 2
    assert [c for c in fake.comments.values() if c.get("issue") == iid and
            "synthetic fixture note two" in (c.get("body") or "")], fake.comments
    assert cli("linear-unenrol")["exit"] == 0


def test_the_kept_remote_id_map_is_never_adopted_by_another_board(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 83bb8fd9f366: unenrol keeps ``kanban_linear_out_sent`` live; the W3 copy refusal still holds for it."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    kb.create_task(conn, title="alpha card", body="")
    conn.close()
    assert cli("linear-sync")["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert "kanban_linear_out_sent" in _tables(conn) and lo.linear_settings(conn) is None
        with pytest.raises(lo.LinearOutRefused) as exc:
            lo.enroll(conn, "ns-synthetic", board="copy")
        assert exc.value.code == lo.REFUSE_REPAIR and "['default'], not 'copy'" in str(exc.value)
        assert "kanban_capture_meta" not in _tables(conn)                   # nothing enrolled


def test_linear_operator_verbs_refused_to_non_admin_chat(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 753192a4b07a / 181732344480: a non-admin ``/kanban`` sender cannot sync, unenrol or release; the
    shell path still runs them."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    for rest in ("linear-sync", "linear-unenrol", "linear-release t_00000000 --stands person"):
        out = kc.run_slash(rest, chat_admin=False)
        assert f"/kanban {rest.split()[0]} refused" in out and "Nothing was changed" in out, out
    assert fake.requests == []
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")             # Prism 6a7cc4fa3617: a browser cli.exec child is refused too
    for rest in (["linear-sync"], ["linear-unenrol"], ["linear-release", "t_00000000", "--stands", "person"]):
        step = cli(*rest)
        assert step["exit"] != 0 and f"/kanban {rest[0]} refused" in step["stderr"], step
    assert fake.requests == []
    monkeypatch.delenv(kc.WEB_CHAT_ENV)
    assert cli("linear-sync")["exit"] == 0                                  # shell: unchanged
    assert cli("linear-unenrol")["exit"] == 0


def test_unenrol_refuses_with_the_held_cards_and_changes_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    kb.create_task(conn, title="alpha card", body="")
    held = kb.create_task(conn, title="Customer invoice 4411 overdue", body="")   # egress-refused: stays pending
    conn.close()
    assert cli("linear-sync")["exit"] == 3
    with contextlib.closing(kb.connect()) as conn:
        before = _tables(conn)
    step = cli("linear-unenrol")
    assert step["exit"] == 2 and f"card:{held}" in step["stderr"] and "refused" in step["stderr"], step
    assert "archived:" not in step["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _tables(conn) == before and lo.linear_settings(conn) is not None
    step = cli("linear-unenrol", "--name", held)                          # named: let go
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_settings(conn) is None


def test_unenrol_refuses_a_board_never_enrolled(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    step = cli("linear-unenrol")
    assert step["exit"] == 2 and "not enrolled for Linear" in step["stderr"] and fake.requests == [], step


def test_unenrol_poll_failure_unenrols_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    assert cli("linear-sync")["exit"] == 0

    def down(v):
        raise OSError("synthetic poll outage")
    fake._Issues = down
    step = cli("linear-unenrol")
    assert step["exit"] == 3 and "poll: failed: LinearError" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_settings(conn) is not None


# --- 2. linear-release ------------------------------------------------------------------------------------------------

def test_release_person_applies_linear_text_then_flushes_and_prints_the_receipt(tmp_path, monkeypatch,
                                                                                all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    card, iid = _conflicted_card(tmp_path, monkeypatch, fake)
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 0, step
    assert f"released {card}: the person's text in Linear stands" in step["stdout"]
    assert "flush: confirmed " in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body == "synthetic person text"
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert fake.issues[iid]["description"] == "synthetic person text"


def test_release_agent_lets_the_next_sync_send_the_agents_text(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    card, iid = _conflicted_card(tmp_path, monkeypatch, fake)
    step = cli("linear-release", card, "--stands", "agent")
    assert step["exit"] == 0 and f"released {card}: the agent's text stands" in step["stdout"], step
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED and kb.get_task(conn, card).body == "synthetic record green"
    assert fake.issues[iid]["description"] == "synthetic record green"


def test_release_refusals_exit_2_with_the_code(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    card, iid = _conflicted_card(tmp_path, monkeypatch, fake)
    fake.stale[iid] = 1                                                   # the two reads differ
    fake._old[iid] = {**fake._node(fake.issues[iid]), "description": "an older read"}
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and "linear_conflict_unstable" in step["stderr"], step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFLICT
        other = kb.create_task(conn, title="bravo card", body="")
    step = cli("linear-release", other, "--stands", "agent")
    assert step["exit"] == 2 and "linear_no_conflict" in step["stderr"], step


# --- 3 + 4. separate OS processes over one file-backed fake Linear ---------------------------------------------------

_CHILD = textwrap.dedent('''
    import argparse, contextlib, fcntl, io, json, os, sys, time
    sys.path.insert(0, sys.argv[1])
    from tests.hermes_cli.test_kanban_linear_transport import FakeLinear
    from hermes_cli import kanban as kc, kanban_linear_transport as lt

    class FileLinear(FakeLinear):
        """FakeLinear whose state lives in a JSON file; one request at a time across processes."""
        def __init__(self, path):
            super().__init__()
            self.path = path

        def post(self, url, body, headers, timeout):
            with open(self.path + ".lock", "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                st = json.load(open(self.path)) if os.path.exists(self.path) else {}
                for k, v in st.items():
                    setattr(self, k, set(v) if k == "lose" else v)
                try:
                    return super().post(url, body, headers, timeout)
                finally:
                    keep = {k: (sorted(v) if isinstance(v, set) else v) for k, v in vars(self).items()
                            if k != "path"}
                    json.dump(keep, open(self.path + ".tmp", "w"))
                    os.replace(self.path + ".tmp", self.path)
                    if json.loads(body)["operationName"] in st.get("die_after", ()):
                        os._exit(9)   # the send is recorded; nothing after it (read-back, _confirm) runs

    fake = FileLinear(sys.argv[2])
    real = lt.build
    lt.build = lambda e, **kw: real(e, post=fake.post, token_source=lambda: "token-synthetic")
    lt.READ_DELAYS = (0.0,)
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    mode, rest = sys.argv[3], sys.argv[4:]

    def run(*argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = kc.kanban_command(parser.parse_args(["--board", "default", *argv]))
        return rc, out.getvalue() + err.getvalue()

    if mode == "verb":
        rc, text = run(*rest)
        print(text)
        sys.exit(rc)
    me, gate = rest[0], rest[1]       # race: one claim per card, both processes released together per round
    results = []
    for i, card in enumerate(rest[2:]):
        open(f"{gate}.{i}.{me}", "w").close()
        while len([p for p in os.listdir(os.path.dirname(gate)) if p.startswith(os.path.basename(gate) + f".{i}.")]) < 2:
            time.sleep(0.001)
        results.append(run("claim", card)[0])
    print(json.dumps(results))
''')


def _child(tmp_path, store: Path, *argv: str, wait: bool = True):
    script = tmp_path / "w5_child.py"
    if not script.exists():   # never rewrite it under a racer that is still reading it
        script.write_text(_CHILD, encoding="utf-8")
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    cmd = [sys.executable, str(script), str(REPO), str(store), *argv]
    if wait:
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _store(store: Path) -> dict:
    return json.loads(store.read_text(encoding="utf-8"))


def test_a_first_enrolment_is_never_seen_half_done(tmp_path, monkeypatch):
    """A second linear-sync that starts at any moment of the first enrolment sees a board not enrolled yet, or
    enrolled, and never the tables without their owner row (``linear_needs_repair``)."""
    seen = []

    def look(_sql):
        try:
            seen.append(lo.linear_settings(second) is not None)
        except lo.LinearOutRefused as exc:
            seen.append(exc.code)

    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn, contextlib.closing(kb.connect()) as second:
        kb.create_task(conn, title="alpha card", body="")
        conn.set_trace_callback(look)   # before each statement of the first one
        lo.enroll(conn, NS, board="default")
        conn.set_trace_callback(None)
        look("")
    assert seen[0] is False and seen[-1] is True and set(seen) == {False, True}, seen


def test_a_first_enrolment_that_was_killed_leaves_nothing_to_repair(tmp_path, monkeypatch):
    conn = _cli_board(tmp_path, monkeypatch)
    kb.create_task(conn, title="alpha card", body="")
    seed = cap.seed_linear_exclusions

    def killed(c, **kw):
        if cap.enrollment(c) is not None:   # past the size check, which seeds and rolls back
            raise KeyboardInterrupt
        seed(c, **kw)

    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(cap, "seed_linear_exclusions", killed)
        lo.enroll(conn, NS, board="default")
    conn.close()
    again = _child(tmp_path, tmp_path / "linear.json", "verb", "linear-sync")
    assert again.returncode == 0, again.stdout + again.stderr


def test_two_processes_race_claim_on_a_confirmed_card_twenty_times(tmp_path, monkeypatch):
    conn = _cli_board(tmp_path, monkeypatch)
    cards = [kb.create_task(conn, title=f"alpha card {n}", body="", assignee="lane-a") for n in range(20)]
    conn.close()
    store = tmp_path / "linear.json"
    sync = _child(tmp_path, store, "verb", "linear-sync")
    assert sync.returncode == 0, sync.stdout + sync.stderr
    with contextlib.closing(kb.connect()) as conn:
        assert all(lo.card_state(conn, c) == lo.CONFIRMED for c in cards)
        assert all(kb.get_task(conn, c).status == "ready" for c in cards)
    gate = tmp_path / "gate"
    racers = [_child(tmp_path, store, "race", name, str(gate), *cards, wait=False) for name in ("p1", "p2")]
    outs = [p.communicate(timeout=300) for p in racers]
    assert [p.returncode for p in racers] == [0, 0], outs
    rcs = [json.loads(out.strip().splitlines()[-1]) for out, _ in outs]
    with contextlib.closing(kb.connect()) as conn:
        for i, card in enumerate(cards):
            assert sorted([rcs[0][i] != 0, rcs[1][i] != 0]) == [False, True], (i, rcs[0][i], rcs[1][i])
            assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (card,)).fetchone()[0] == 1
            assert kb.get_task(conn, card).status == "running"
    issues = _store(store)["issues"]
    assert len(issues) == 20 and all(i["state"] == "state-running" for i in issues.values())


def test_a_process_killed_after_the_batch_mutation_resumes_without_a_second_create(tmp_path, monkeypatch):
    """Killed after the create batch, before provider readback and the index write. A fresh sync publishes only
    the verified index and creates no issue or comment a second time."""
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    for n in range(3):
        kb.add_comment(conn, card, "lane-a", f"synthetic comment {n}")
    conn.close()
    store = tmp_path / "linear.json"
    store.write_text(json.dumps({"die_after": ["WriteBatch"]}), encoding="utf-8")
    killed = _child(tmp_path, store, "verb", "linear-sync")
    assert killed.returncode == 9, killed.stdout + killed.stderr
    st = _store(store)
    assert st["http"][-1] == "WriteBatch" and len(st["issues"]) == 1 and len(st["comments"]) == 3
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING                  # _confirm never committed
    st.pop("die_after", None)
    store.write_text(json.dumps(st), encoding="utf-8")
    n = len(st["requests"])
    fresh = _child(tmp_path, store, "verb", "linear-sync")
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    st = _store(store)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED
        iid = _rid(conn, "card", card)
    assert list(st["issues"]) == [iid] and len(st["comments"]) == 3
    again = [op for op, _ in st["requests"][n:]]
    assert again.count("AttachmentCreate") == 1 and not {"IssueCreate", "IssueUpdate", "CommentCreate"} & set(again), again
