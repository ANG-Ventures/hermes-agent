"""A pattern search that looks at the scan's time limit between tries.

Its own module so that a process from before an in-place update, whose ``parser_budget`` is already loaded, can
still load a new ``cron.lifecycle_guard``: the approval scan reads a failed import there as "nothing found".
"""

import re
from collections.abc import Iterator

from approval.detection.parser_budget import check_time


def iter_matches(pattern: re.Pattern[str], text: str, opening: re.Pattern[str]) -> Iterator[re.Match[str]]:
    """``pattern.finditer(text)`` for a pattern whose matches all begin where the zero-width *opening* matches,
    tried at each such place in turn: one search over the whole text cannot be interrupted."""
    end = 0
    for at in opening.finditer(text):
        check_time()
        if at.start() >= end and (match := pattern.match(text, at.start())):
            yield match
            end = match.end()
