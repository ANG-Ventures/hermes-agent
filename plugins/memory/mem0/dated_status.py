"""Which background-review facts are dated snapshots (mem0.json ``review_refuse_dated_status``)."""

from __future__ import annotations

import re

# "<subject> state 2026-12-22 23:00 PT: ...", "... status as of Dec 22 ...": the name of a snapshot, in the
# opening of the fact. "state since <date>" and a date further on are how lasting facts are written.
_DATED_STATUS = re.compile(
    r"\b(?:state|status|progress|snapshot),?(?: (?:as of|at|on|found|measured))* (?:today\b|20\d\d-\d\d-\d\d"
    r"|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?"
    r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.? \d{1,2}\b)", re.IGNORECASE)


def is_dated_status(fact: str) -> bool:
    return bool(_DATED_STATUS.search(fact[:160]))
