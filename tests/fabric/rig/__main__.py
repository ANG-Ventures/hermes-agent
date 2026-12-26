"""The fabric's merged parts run as one system on up to three computers (card t_14ebdae0): the receiver with search, the
sync loop, the session lease with the real coordinator, the pull of a moved session, and the two search tools.

    python -m tests.fabric.rig --hermes-home TREE                                  everything on this computer
    python -m tests.fabric.rig --hermes-home TREE --b HOST:CHECKOUT --central HOST:CHECKOUT --address IP

This computer is host A. ``--b`` and ``--central`` are reached with ``ssh HOST`` and run CHECKOUT/.venv/bin/python; the
checkout there must be this commit. TREE is a hermes-home checkout on the central computer: its ``scripts/allocd.py``
is the coordinator. ``--address`` is the central computer's address as A and B reach it.

Nothing live is touched: each side works in a new directory under ``--scratch``, which is its HOME and HERMES_HOME, and
removes it at the end. If this driver dies or an ssh link drops, a side ends with its current step, 90 s later at most.
Every text is made up. The receiver, the coordinator and the
fallback copy listen on loopback; what listens on ``--address`` is a TLS front with a certificate made for the run.
The front is also what cuts a push in the middle.

It prints one line per step, and then PASS with the numbers or FAIL with the first difference. The move has no
stand-in: the lease client's grants reach the shipped loop process through its file, the pull is ``fabric.sync.pull``,
and the session goes from A to B and back to A.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from typing import Any

from tests.waiting import wait_until

from .side import BIG, MOVED, PROBE, Difference, Link, expect


def _write(a: Any, b: Any) -> None:
    """Each kind of write reaches the copy before the next, so that each is a push of its own and not one whole copy."""
    kinds: tuple[Callable[[Any, str, str], None], ...] = (
        lambda host, home, session: host.talk(home, session, f"{session.split('-')[0]}one"),
        lambda host, home, session: host.edit(home, session),
        lambda host, home, session: host.compact(home, session),
        lambda host, home, session: host.usage(home, session),
        lambda host, home, session: host.talk(home, session, f"{session.split('-')[0]}two", turns=2))
    for write in kinds:
        for host, home, session in ((a, "home-1", MOVED), (a, "home-1", PROBE), (a, "home-2", "a-other"),
                                    (b, "home-1", "b-own")):
            write(host, home, session)
        a.settled([])
        b.settled([])


def _cuts(central: Any, a: Any, b: Any, say: Callable[[str], None]) -> None:
    """The receiver is killed in the middle of a push and again before an answer; the search goes on from the copy."""
    central.copy_up()
    central.cut_next("request")
    a.talk("home-2", "a-other", "bigpush", turns=1, pad=BIG)
    central.cut_done()
    expect(central.stored("a-other", "topic-bigpush") == 0, "rows of a push that was read by half are in the store")
    found = b.find("topic-movedone")
    for tool, answer in found.items():
        expect(MOVED in answer["sessions"], f"with the receiver down, {tool} on B does not find A's text: {answer}")
        expect("fallback copy that is" in answer["note"], f"{tool} does not say that a fallback copy answered: {answer}")
    say(f"receiver killed with half a push read; B searched meanwhile: {found['lcm_grep']['note']}")
    central.receiver_up()
    a.settled([])
    central.cut_next("answer")
    a.talk("home-1", MOVED, "lostanswer", turns=1)
    central.cut_done()
    stored = central.stored(MOVED, "topic-lostanswer")
    expect(stored == 4, f"the push whose answer was withheld left {stored} of its 4 rows in the store")
    central.receiver_up()
    a.settled([])
    expect(a.ask("tails") == [], f"a tail was filed: {a.ask('tails')}")
    say("receiver killed again after a push was applied and before its answer; the copy is whole and has no tail")


def _summaries(copy: dict[str, Any]) -> list[str]:
    return [node["summary"] for node in copy.get("lcm", {}).get("nodes", [])]


def _move(a: Any, b: Any, say: Callable[[str], None]) -> dict[str, Any]:
    """MOVED and PROBE go from A to B, with the parts as they ship; what A held of MOVED before."""
    for session in (MOVED, PROBE):
        refused = b.grant(session)
        expect(refused.get("refused"), f"B was granted {session} while A holds it: {refused}")
    a.settled([])
    before = {"history": a.history("home-1", MOVED), "grant": a.held(MOVED),
              "summaries": _summaries(a.ask("session", session_id=MOVED))}
    expect(before["summaries"], "A's session has no summary tree to move")
    for session in (MOVED, PROBE):
        expect(a.give_back(session), f"the coordinator did not take {session} back")
        epoch = b.grant(session).get("epoch")
        expect(epoch == 2, f"B holds {session} at epoch {epoch}, not 2")
        nodes = b.pull("home-1", session)
        expect(nodes and not any(nodes.values()), f"lcm_expand on B, by the numbers {session}'s live text names: {nodes}")
    say(f"lease moved: A's grant was renewed, B was refused while A held it ({refused['reason']}), and holds epoch 2 "
        f"after A gave it back; B pulled both, and lcm_expand answers for the {len(nodes)} node(s) the live text names")
    b.talk("home-1", MOVED, "continued")
    b.compact("home-1", MOVED)
    b.talk("home-1", MOVED, "afterwards", turns=1)
    return before


def _after(a: Any, b: Any, before: dict[str, Any], say: Callable[[str], None]) -> None:
    """MOVED is one conversation, B's; nothing A still has of it counts; and it goes back to A whole."""
    b.settled([])
    copy = b.ask("session", session_id=MOVED)
    rows, old = b.history("home-1", MOVED), before["history"]
    live = [row["message_uid"] for row in copy["messages"] if row["active"]]
    expect(rows[:len(old)] == old, "the moved session does not begin with the rows A wrote")
    summaries = _summaries(copy)
    expect(summaries[:len(before["summaries"])] == before["summaries"] and len(summaries) > len(before["summaries"]),
           f"the summary tree is not A's with B's nodes after it: {before['summaries']}, now {summaries}")
    expect(len(rows) > len(old) and len(live) == len(set(live)), "the moved session has a live message twice, or no new one")
    expect((copy["position"]["host"], copy["position"]["epoch"]) == (b.name, 2), f"the copy is at {copy['position']}")
    tails = [tail for tail in b.ask("tails") if tail["session_id"] == MOVED]
    expect(tails == [], f"the moved session has a tail: {tails}")
    expect(set(push[1] for push in b.pushes(MOVED) + b.pushes(PROBE)) == {"applied"},
           f"B's shipped loop did not apply every push of the moved sessions: {b.pushes(MOVED) + b.pushes(PROBE)}")
    found = a.find("topic-continued")
    expect(all(MOVED in answer["sessions"] and not answer["note"].startswith("No central")
               for answer in found.values()), f"A does not find what B wrote in the moved session: {found}")
    say(f"moved session: {len(old)} rows from A and {len(rows) - len(old)} from B in one conversation at epoch 2, "
        "pushed by the loop as it ships, no tail")
    a.talk("home-1", MOVED, "toolate", turns=1)
    seen = a.old_grant(MOVED, before["grant"])
    expect((seen["renew"], seen["release"], seen["may_work"]) == ("moved", [], False), f"A's old grant was honoured: {seen}")
    expect(seen["pushes"] and set(seen["pushes"]) == {"tail"}, f"a push under A's old grant was not set aside: {seen}")
    expect(b.ask("session", session_id=MOVED) == copy, "a push under A's old grant changed the moved session")
    say(f"A's old grant: renew says {seen['renew']}, release is refused, its pushes are {sorted(set(seen['pushes']))}")
    expect(b.give_back(MOVED), "the coordinator did not take the moved session back from B")
    epoch = a.grant(MOVED).get("epoch")
    expect(epoch == 3, f"A holds the returned session at epoch {epoch}, not 3")
    nodes = a.pull("home-1", MOVED)
    expect(nodes and not any(nodes.values()), f"lcm_expand on A after the return: {nodes}")
    expect(a.history("home-1", MOVED) == rows, "the session came back to A with other rows than B had")
    a.talk("home-1", MOVED, "returned", turns=1)
    a.settled([PROBE])
    copy = a.ask("session", session_id=MOVED)
    expect((copy["position"]["host"], copy["position"]["epoch"]) == (a.name, 3), f"the copy is at {copy['position']}")
    expect(len(copy["messages"]) == len(rows) + 4, f"the copy holds {len(copy['messages'])} rows, B had {len(rows)}")
    tails = sorted((tail["host"], tail["epoch"]) for tail in a.ask("tails") if tail["session_id"] == MOVED)
    expect(tails == [(a.name, 1)], f"the tails of the moved session are {tails}, not A's late rows of epoch 1 alone")
    say(f"the session went back to A: its {len(rows)} rows replaced the {len(before['history']) + 4} A still had, "
        "A continued it at epoch 3, and the copy is A's store again")


def drive(args: argparse.Namespace) -> int:
    started, links = time.monotonic(), []

    def say(text: str) -> None:
        print(f"[{time.monotonic() - started:6.1f} s] {text}", flush=True)

    try:
        for kind, where in (("central", args.central), ("host", ""), ("host", args.b)):
            links.append(Link(kind, where, args.scratch))
        central, a, b = links
        doors = central.start(args.address, args.hermes_home)
        for host, name, homes in ((a, "host-a", ["home-1", "home-2"]), (b, "host-b", ["home-1"])):
            host.start(name, homes, doors)
            host.name = name
        say(f"receiver and coordinator on {central.computer}, A = {a.computer} with 2 homes, B = {b.computer} with 1")
        first = a.grant(MOVED)
        a.grant(PROBE)
        expect(first.get("epoch") == 1, f"A's first grant: {first}")
        a.sync_up()
        b.sync_up()
        _write(a, b)
        say("appends, an edit, a compaction and a usage row in 4 sessions, each pushed: the copy is each store, row for row")
        for tool, answer in b.find("topic-movedone").items():
            expect(MOVED in answer["sessions"] and "allback" not in answer["note"], f"{tool} on B: {answer}")
        say("session_search and lcm_grep on B find the text only A wrote, from the receiver")
        _cuts(central, a, b, say)
        wait_until(lambda: a.held(MOVED)["expires_at_ms"] > first["expires_at_ms"], 60, 1.0, "a renewal")
        before = _move(a, b, say)
        _after(a, b, before, say)
        totals = [a.settled([PROBE]), b.settled([MOVED])]
        pushes = a.pushes() + b.pushes()
        print("PASS {} rows, {} sessions, {} summary nodes equal in the central copy | {} pushes, {} bytes, {:.2f} s in "
              "pushes | {:.0f} s | no stand-in: the move is the parts as they ship | A {}, B {}, central {}".format(
                  *(sum(total[name] for total in totals) for name in ("rows", "sessions", "nodes")), len(pushes),
                  sum(push[3] for push in pushes), sum(push[4] for push in pushes), time.monotonic() - started,
                  a.computer, b.computer, central.computer), flush=True)
        return 0
    except (Difference, AssertionError) as error:
        print(f"FAIL {error}", flush=True)
        return 1
    finally:
        for link in reversed(links):
            link.end()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hermes-home", required=True, help="a hermes-home checkout on the central computer")
    parser.add_argument("--b", default="", metavar="HOST:CHECKOUT")
    parser.add_argument("--central", default="", metavar="HOST:CHECKOUT")
    parser.add_argument("--address", default="127.0.0.1")
    parser.add_argument("--scratch", default="/srv/ci/scratch", help="on every computer (default: %(default)s)")
    args = parser.parse_args()
    return drive(args)


if __name__ == "__main__":
    sys.exit(main())