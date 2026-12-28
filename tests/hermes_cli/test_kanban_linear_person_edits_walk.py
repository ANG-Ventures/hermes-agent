"""t_510f33a5: seeded random walks of two people, an agent and an operator on one card of a ``person_edits`` board. One test
decides when a card is held and when the hold ends, so no hold is made anew for the same fields and none outlives its
reason. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import random
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person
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

    def key(self) -> tuple:
        """The held text fields, and whether only the person can end it."""
        return tuple(w for reason in self.b.held for w in reason.split() if w in (*lo.TEXT_FIELDS, person.UNTAKEN))

    def why(self, *more) -> str:
        """The walk so far, for a failure."""
        return "\n".join(map(str, ("", *self.log, *more))).replace(LONG, "LONG")

    def look(self) -> tuple:
        b = self.b
        return b.held, len(b.said()), len(b.fake.comments), b.local, b.issue, b.fake.issues[b.iid]["state"], b.state

    def do(self, *argv: str, readable: bool = True) -> None:
        """One command; the hold is said again only for other fields, and nothing refused leaves."""
        key, said = self.key(), len(self.b.said())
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

    def move(self) -> None:
        self.person(state=f"state-{self.rng.choice(STATES)}", who=self.rng.choice((PERSON, OTHER)))

    def release(self) -> None:
        self.do("linear-release", self.b.card, "--stands", self.rng.choice(("person", "agent")))

    def unreadable(self) -> None:
        self.do("linear-sync", readable=False)

    def act(self) -> None:
        collision = self.key() and person.UNTAKEN not in self.key()   # nothing but a release ends one
        self.rng.choices((self.a_person, self.an_agent, self.beside, self.move, self.release, self.unreadable),
                         (6, 6, 4, 1, 8 if collision else 1, 1))[0]()

    def settle(self, idle: int = 5) -> None:
        self.do("linear-sync")
        after = self.look()
        for _ in range(idle):
            self.do("linear-sync")
            assert self.look() == after, self.why(after, self.look())

    def corrected(self) -> None:
        """The person corrects what an untaken hold names, and nothing else: it has ended at the next sync. (On the masked
        board a description needs its mark back, which this does not write.)"""
        if person.UNTAKEN in self.key() and not (self.masked and "body" in self.key()):
            self.person(**{{"title": "title", "body": "description"}[f]: "bravo step two" for f in self.key()[:-1]})
            self.do("linear-sync")
            assert not self.key(), self.why()


def walk(b: Board, seed: int, board: str, rounds: int = 6) -> None:
    w = Walk(b, seed, board)
    for _ in range(rounds):
        for _ in range(w.rng.randint(1, 4)):
            w.act()
        w.settle()
        w.corrected()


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
