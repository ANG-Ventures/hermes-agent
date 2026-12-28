"""t_510f33a5: seeded random walks of two people, an agent and an operator on one card of a ``person_edits`` board. One test
decides when a card is held and when the hold ends, so no hold is made anew for the same fields and none outlives its
reason. t_9ff7880c: what has to be held is said here a second time, from the texts of both sides alone (:meth:`Walk.judge`),
and no text of either side is lost. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import random
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person
from hermes_cli.kanban_linear_mask import MARK
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE, VALUE
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, LONG, OLD, Board, _masks

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
MOVES, OTHER = f"        person_moves: [{PERSON}]\n", "user-other"
REAL_TEXT = '        real_text: {approved_ref: "12345678901234567"}\n'   # the split profile has it
PLAIN_REFUSED = "Quarterly plan for Dana"                          # a board of synthetic words sends no such text
STATES = ("todo", "ready", "blocked", "review")


class Walk:
    def __init__(self, b: Board, seed: int, board: str) -> None:
        self.b, self.rng, self.log, self.masked = b, random.Random(seed), [], board == "masked"
        bad = PLAIN_REFUSED if board == "plain" else LINE
        # (what may be sent, what may not)
        self.titles = (OLD, AGENT, HUMAN), (LONG, f"{LONG} bravo", bad)
        self.bodies = ("alpha note", "alpha step", "bravo step"), (bad, f"alpha step\n{bad}")
        self.refused = (VALUE, PLAIN_REFUSED, LONG)
        self.agreed = self.differ()[1]

    def key(self) -> tuple:
        """The held text fields, and whether only the person can end it."""
        return tuple(w for reason in self.b.held for w in reason.split() if w in (*lo.TEXT_FIELDS, person.UNTAKEN))

    def differ(self) -> tuple:
        """The text fields that are not the same on both sides, and what each side has: ``{field: (board, Linear)}``."""
        texts = dict(zip(lo.TEXT_FIELDS, zip(self.b.local, self.b.issue)))
        same = {f for f, (mine, theirs) in texts.items() if mine == theirs or MARK in (theirs or "") and MARK not in mine
                and VALUE in mine and mine.startswith(theirs.partition(MARK)[0].rstrip())}
        return texts.keys() - same, texts

    def unsendable(self, field: str, text: str, there: str) -> bool:
        """The board may not send ``text``. A masked description leaves as its mark, but not once Linear has it in full, or
        with nothing before the mark."""
        if field == "body" and self.masked:
            return VALUE in text and (text == there or text.startswith(LINE))
        return any(bad in text for bad in self.refused)

    def judge(self) -> None:
        """After a sync. A text that waits has a hold, or is one the board may not send; an untaken hold has a text that waits,
        which could leave if the person corrected theirs."""
        differ, texts = self.differ()
        own = [f for f in differ if texts[f][0] != self.agreed[f][0] and self.unsendable(f, *texts[f])]   # not one of theirs
        if any("status" in reason for reason in self.b.held):
            return   # a move goes first
        assert bool(differ) <= bool(self.b.held or own), self.why("waits, and nobody is told", differ)
        assert person.UNTAKEN not in self.key() or differ and not own, self.why("the person cannot help", differ, own)

    def why(self, *more) -> str:
        """The walk so far, for a failure."""
        return "\n".join(map(str, ("", *self.log, *more))).replace(LONG, "LONG")

    def look(self) -> tuple:
        b = self.b
        return b.held, len(b.said()), len(b.fake.comments), b.local, b.issue, b.fake.issues[b.iid]["state"], b.state, \
            b.fake.http.count("WriteBatch")   # an idle sync sends nothing

    def do(self, *argv: str, readable: bool = True) -> None:
        """One command; the hold is said again only for other fields, and nothing refused leaves."""
        key, said, (differ, before) = self.key(), len(self.b.said()), self.differ()
        self.log.append((*argv, "" if readable else "stores unreadable"))
        with self.b.monkeypatch.context() as m:
            if not readable:
                m.setattr("agent.redact.known_secret_classes", lambda text: None)
            step = self.b.run(*argv)
        self.log.append((step["exit"], self.b.held, len(self.b.said())))
        assert argv != ("linear-sync",) or step["exit"] in (0, 3), step   # 2: this board does not sync at all
        assert len(self.b.said()) <= said + (key != self.key()), self.why()
        sent = self.b.fake.sent_text()
        assert not [text for text in self.refused if text in sent], self.why()
        if argv != ("linear-sync",):
            return
        after = self.differ()[1]
        for f in differ if len(differ) == 2 else ():   # the other one waits: a text beside it has to be sendable
            other, = set(lo.TEXT_FIELDS) - {f}
            taken = after[f][0] != before[f][0] and self.unsendable(f, after[f][0], after[f][1])
            assert not taken or self.unsendable(other, *before[other]) or before[other][0] == self.agreed[other][0], \
                self.why("a text was taken that keeps the agent's from leaving", f)
        same = set(lo.TEXT_FIELDS) - self.differ()[0]
        self.agreed = {f: after[f] if f in same else self.agreed[f] for f in lo.TEXT_FIELDS}

    def person(self, **fields) -> None:
        self.log.append(("person", fields))
        self.b.fake.person_edit(self.b.iid, **fields)

    def a_person(self) -> None:
        self.person(**self.fields(0.5, "title", "description", lambda bucket: bucket))

    def an_agent(self) -> None:   # a refused text of its own stops the card, held or not
        fields = self.fields(0.05, "--title", "--body", lambda bucket: str(bucket * 20))
        self.do("edit", self.b.card, *(word for field in fields.items() for word in field))

    def fields(self, refused: float, title: str, body: str, priority) -> dict:
        rng, bad = self.rng, self.rng.random() < refused
        texts = {title: rng.choice(self.titles[bad]), body: rng.choice(self.bodies[bad])}
        bucket = {"--priority" if title.startswith("--") else "priority": priority(rng.randint(1, 4))}
        return rng.choices(({title: texts[title]}, {body: texts[body]}, texts, bucket), (4, 4, 1, 1))[0]

    def beside(self) -> None:
        """A text only the person can correct, and one of the agent's that waits for it."""
        theirs, mine = self.rng.sample((("title", "--title", self.titles), ("description", "--body", self.bodies)), 2)
        self.person(**{theirs[0]: self.rng.choice(theirs[2][1])})
        self.do("edit", self.b.card, mine[1], self.rng.choice(mine[2][0]))

    def taken(self) -> None:
        """A text the board takes while nothing waits, and may not send; then the agent's priority, a text of theirs that it may
        not send either, and one that it may."""
        theirs, mine = self.rng.sample((("title", "--title", self.titles), ("description", "--body", self.bodies)), 2)
        self.settle(0)
        self.person(**{theirs[0]: self.rng.choice(theirs[2][1])})
        self.settle(1)
        texts = [(mine[1], self.rng.choice(mine[2][bad])) for bad in (1, 0)]
        for option, value in (("--priority", str(self.rng.randint(1, 99))), *texts):
            self.do("edit", self.b.card, option, value)
            self.settle(1)

    def stranded(self) -> None:
        """Both write a title, the person one the board may not send; the agent's description would have to wait for it. Or
        the person writes a description too, after the hold for the title."""
        self.settle(0)
        self.do("edit", self.b.card, "--title", f"{AGENT} {len(self.log)}", "--body", f"alpha step {len(self.log)}")
        self.person(title=self.rng.choice(self.titles[1]))
        self.do("linear-sync")
        if self.rng.random() < 0.5:
            self.person(description=f"bravo step {len(self.log)}")
        self.release()

    def move(self) -> None:
        self.person(state=f"state-{self.rng.choice(STATES)}", who=self.rng.choice((PERSON, OTHER)))

    def release(self) -> None:
        """It drops no text of a field the hold does not name, and leaves no text that keeps the agent's from leaving."""
        stands, named, (_, before), agreed = self.rng.choice(("person", "agent")), self.b.held, self.differ()[:2], self.agreed
        self.do("linear-release", self.b.card, "--stands", stands)
        if not named or self.log[-1][0] == 2 or "status" in named[0]:
            return
        if stands == "agent":   # decided: the board's text goes over Linear's, now or once another hold has ended
            self.agreed = {f: (mine, before[f][1] if f in named[0].split() else theirs) for f, (mine, theirs) in agreed.items()}
        self.do("linear-sync")
        after = self.differ()[1]
        for f in set(lo.TEXT_FIELDS) - set(named[0].split()):
            for side, text in enumerate(before[f]):
                assert text == agreed[f][side] or text in after[f] or MARK in text, self.why("lost by the release", f, text)
        assert stands == "agent" or person.UNTAKEN not in self.key(), self.why("released, and still in the way")

    def unreadable(self) -> None:
        self.do("linear-sync", readable=False)

    def act(self) -> None:
        collision = self.key() and person.UNTAKEN not in self.key()   # a release ends one, or the same text on both sides
        self.rng.choices((self.a_person, self.an_agent, self.beside, self.taken, self.stranded, self.move, self.release,
                          self.unreadable), (6, 6, 4, 2, 1, 1, 8 if collision else 1, 1))[0]()

    def settle(self, idle: int = 5) -> None:
        self.do("linear-sync")
        after = self.look()
        for _ in range(idle):
            self.do("linear-sync")
            assert self.look() == after, self.why(after, self.look())
        self.judge()

    def corrected(self) -> None:
        """The person corrects what an untaken hold names, and nothing else: it has ended at the next sync. (On the masked
        board a description needs its mark back, which this does not write.)"""
        if person.UNTAKEN in self.key() and not (self.masked and "body" in self.key()):
            self.person(**{{"title": "title", "body": "description"}[f]: "bravo step two" for f in self.key()[:-1]})
            self.do("linear-sync")
            assert not self.key(), self.why()

    def agreed_again(self) -> None:
        """The person writes what the board has in every field a collision names: it has ended at the next sync."""
        mine = {f: text for f, text in zip(lo.TEXT_FIELDS, self.b.local) if f in self.key()}
        if mine and person.UNTAKEN not in self.key() and not any(bad in text for bad in self.refused for text in mine.values()):
            self.person(**{{"title": "title", "body": "description"}[f]: text for f, text in mine.items()})
            self.do("linear-sync")
            assert not set(mine) & set(self.key()), self.why()


def walk(b: Board, seed: int, board: str, rounds: int = 6) -> None:
    w = Walk(b, seed, board)
    for _ in range(rounds):
        for _ in range(w.rng.randint(1, 4)):
            w.act()
        w.settle()
        w.corrected()
        w.agreed_again()


@pytest.mark.parametrize("seed", [1, 51])
@pytest.mark.parametrize("board", ["plain", "moves", "split", "masked"])
def test_a_hold_is_said_once_for_its_fields_and_ends_with_its_reason(tmp_path, monkeypatch, all_assignees_spawnable, board,
                                                                      seed):
    b = Board(tmp_path, monkeypatch, split=board in ("split", "masked"))
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + {"plain": "", "moves": REAL_TEXT + MOVES}.get(board, MOVES))
    if board == "masked":
        _masks(b)
    elif board == "moves":
        monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())   # the split profile has readable stores
    walk(b, seed, board)
