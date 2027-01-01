#!/usr/bin/env python3
"""Send the owner ONE drill text and then ONE drill call, through owner reach's own send path, on short timers.

  venv/bin/python scripts/owner_reach_drill.py                 # prints what it would send
  venv/bin/python scripts/owner_reach_drill.py --send-real     # text at 1 min, call at 2 min; minutes from the start

A drill is a separate process: no gateway takes part or needs a restart. It ignores what the owner does and whether
the gateways listen. The rest is ``gateway/owner_reach.py``: ``<root>/state/owner-reach/OFF`` stops it before each
send, the call needs a text proven as received, and the door may refuse (a text to him in the last 10 minutes is
tried again every minute for 15 minutes; a text or call by hand with the drill's own words in the last 30 minutes refuses the call).
Its ledger rows are named ``drill_*``, so they do not count as texts of the day. After 8 real texts
in a day the drill is refused, like any text.

Exit: 0 dry run, or the text was received and the call answered; 1 anything less (the last lines say what).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.owner_reach import OwnerReach, _Question

QUESTION = "DRILL, not a real question: this is a test of owner reach. Did this reach you?"
WHERE = "nowhere, this is a DRILL"  # a name that starts with Discord would need a link to a message
POLL_S = 5


class Drill(OwnerReach):
    def __init__(self, root: Path, **clocks: Any) -> None:
        super().__init__(root, root, {}, **clocks)
        self.call_due = 0.0
        self.answered = False

    def _survey(self, q: _Question) -> tuple[str, float]:
        return "off switch" if os.path.lexists(self.dir / "OFF") else "", self.clock()

    async def _beat(self) -> None:
        """None: the beat file belongs to the running gateway."""

    async def _after_text(self, q: _Question, rc: int, result: str) -> None:
        await super()._after_text(q, rc, result)
        if q.texted:
            q.due = self.call_due

    def _append(self, event: str, key: str, **fields: Any) -> None:
        super()._append(f"drill_{event}", key, drill=True, **fields)
        self.answered = event == "called" and fields["rc"] == 0
        print(f"drill_{event}", *(f"{name}={value}" for name, value in fields.items()), flush=True)


async def run(drill: Drill, text_s: float, call_s: float, sleep: Any = asyncio.sleep) -> bool:
    now = drill.clock()
    drill.call_due = now + call_s
    q = _Question("drill-" + str(int(now)), QUESTION, WHERE, "", now, now + text_s)
    await drill._log("asked", q.key, where=q.where)
    drill.questions[q.key] = q
    while drill.questions:
        await drill.tick("")
        await sleep(POLL_S)
    await asyncio.gather(*drill._tasks)
    return drill.answered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--send-real", action="store_true", help="really text and call the owner")
    parser.add_argument("--text-min", type=float, default=1, help="minutes until the text (default 1)")
    parser.add_argument("--call-min", type=float, default=2, help="minutes until the call (default 2)")
    args = parser.parse_args(argv)
    if not 0 <= args.text_min <= args.call_min:
        parser.error("needs 0 <= --text-min <= --call-min")
    if not args.send_real:
        print(f"would text at {args.text_min:g} min: {QUESTION} (where: {WHERE})")
        print(f"would call at {args.call_min:g} min: {QUESTION}")
        print("Nothing sent. Add --send-real to text and call the owner.")
        return 0
    from hermes_constants import get_default_hermes_root
    return 0 if asyncio.run(run(Drill(get_default_hermes_root()), args.text_min * 60, args.call_min * 60)) else 1


if __name__ == "__main__":
    sys.exit(main())
