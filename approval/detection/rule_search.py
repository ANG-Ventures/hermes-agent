"""Bounded regex search for the approval rules of :mod:`approval.detection.patterns` (t_b9613dde).

``re.search`` cannot be interrupted and its work is not charged to the scanners' step budget, so a rule that goes
back over the same text could run for minutes on a 100 KB command. :class:`Rule` answers exactly what the plain
pattern answers, reads each part once and checks the scan's time limit in between; :class:`LiveRules` skips the
rules that cannot match a variant. The pattern tables keep their text: stored approval keys are cut from it.
"""

import functools
import re
from re import _constants as _sre, _parser as _sre_parser  # ty: ignore[missing-module-member]  # the stdlib's own regex parser

from approval.detection.parser_budget import check_time

RE_FLAGS = re.IGNORECASE | re.DOTALL
# What `_CMDPOS` in patterns.py begins with.
# Every run is possessive: a failed command-name match must not re-split a whitespace run between the
# leading and trailing \s (cubic on a long blank-line run, and re.search holds the GIL while it runs).
# Only the last newline of a whitespace run starts a match: an earlier one consumes the same run and
# reaches the same command word, so trying each would rescan the run once per newline.
COMMAND_START = r'(?:^|\n(?![^\S\n]*+\n)|`|\$\()\s*+'

# Parts of the tables that go back over the same text again and again, each with a form that matches exactly the same
# commands and reads it once. A search cannot be interrupted, so the scan's time limit is only as good as these.
LINEAR_FORMS = [
    (r".*[;&|]+\s*\./", r".*[;&|]\s*\./"),
    # The drive-root rules: what follows the whitespace and the lookahead never begins with whitespace.
    (r"rm\s+(?!(?!(?:[^\r\n;&|]*\s)?(?:/s\b", r"rm\s++(?!(?!(?:[^\r\n;&|]*\s)?(?:/s\b"),
    # The flag straight after `rm  `, or after arguments: whitespace need not be split in every way.
    (r"""\brm\s+(?!--(?:\s|$))(?:(?!\s--(?:\s|$))[^\n"\';|&])*\s(?:-[a-z]*r[a-z]*\b|--recursive\b)""",
     r"""\brm\s++(?:(?<=\s\s)|(?!--(?:\s|$))(?:(?!\s--(?:\s|$))[^\n"\';|&])*\s)(?:-(?=[a-z]*r)[a-z]*+\b|--recursive\b)"""),
    (r"[^;|&\n]*?\s+(?:-s\b", r"[^;|&\n]*?(?<!\s)\s++(?:-s\b"),
    (r"[^;|&\n]*?\s+-[a-z]*[sa][a-z]*\b", r"[^;|&\n]*?(?<!\s)\s++-(?=[a-z]*[sa])[a-z]*+\b"),
    # Only the first of the two things looked for matters (for openssl the last before the pipe is as good as any).
    (r"[^|]*\s+-[dD]\b[^|]*\|", r"(?>[^|]*\s-[dD]\b)[^|]*+\|"),
    (r"[^;|&\n]*?(?:-d\b|--delete\b)[^;|&\n]*?(?:-f", r"(?>[^;|&\n]*?(?:-d\b|--delete\b))[^;|&\n]*?(?:-f"),
    (r"[^;|&\n]*?(?:-f\b|--force\b)[^;|&\n]*?(?:-d", r"(?>[^;|&\n]*?(?:-f\b|--force\b))[^;|&\n]*?(?:-d"),
    (r"\{[^}\s]*(?:delete|exec(?:dir)?)[^}\s]*\}", r"\{(?=[^}\s]*(?:delete|exec))[^}\s]*+\}"),
]

# Rules that begin with a choice of places a command can start: how the pattern opens, and those places.
_COMMAND_PLACES = COMMAND_START.removesuffix(r"\s*+")
OPENINGS = [
    (COMMAND_START, _COMMAND_PLACES),
    (r"(?:\r[^\S\r]*|" + COMMAND_START, r"\r|" + _COMMAND_PLACES),  # windows_hardline._win_cmdpos
    (r"(?:^|[;&|({`]|\n(?![^\S\n]*+\n)", r"^|[;&|({`]|\n(?![^\S\n]*+\n)|\bcmd"),  # powershell at command position
    (r"(?:(?:~|\$home|\$\{home\})/\.ssh(?:/|$)|", r"[~$]|/etc|\.env|id_"),  # a credential file
]


class Rule:
    """One detection pattern, asked only whether it matches.

    ``A.*B`` matches exactly when some B follows the A that ends first, so the parts between top-level ``.*`` are
    looked up one after another instead of trying every pair (three parts took minutes on 20 KB). A part that
    opens with a fixed word, `>` or a command position is tried at each such place in turn, with the time limit
    checked in between."""

    _WORD = r"(?:\((?:\?:)?[\w|-]+\)|[\w-]+)(?![\w?*+{-])"
    _LEAD_RE = re.compile(rf">|\\b{_WORD}")

    def __init__(self, pattern: str):
        for slow, linear in LINEAR_FORMS:
            pattern = pattern.replace(slow, linear)
        self.pattern = pattern
        *heads, last = self._split(self.pattern)
        self._parts: list[tuple[re.Pattern[str] | None, re.Pattern[str]]] = []
        # A head has to END as early as it can; `-[^\\s]*i` is the only kind that could run past its first match.
        for part in (*(head.replace(r"[^\s]*i", r"[^\s]*?i") for head in heads), last):
            opening = next((places for begins, places in OPENINGS if part.startswith(begins)), None)
            if opening is None and (lead := self._LEAD_RE.match(part)):
                opening = f"(?={lead.group()})"
            self._parts.append((re.compile(opening, RE_FLAGS) if opening else None, re.compile(part, RE_FLAGS)))

    @staticmethod
    def _split(pattern: str) -> list[str]:
        parts, depth, start = [], 0, 0
        for token in re.finditer(r"\\.|\[\^?\]?(?:\\.|[^\]\\])*\]|\.\*(?![?+])|[()|]", pattern):
            if token.group() == "(":
                depth += 1
            elif token.group() == ")":
                depth -= 1
            elif token.group() == "|" and depth == 0:
                return [f"(?:{pattern})"]  # wrapped, so the first alternative is not taken for the opening word
            elif token.group() == ".*" and depth == 0:
                parts.append(pattern[start:token.start()])
                start = token.end()
        return [*parts, pattern[start:]]

    def search(self, text: str) -> re.Match | None:
        match, pos = None, 0
        for number, (opening, part) in enumerate(self._parts, 1):
            if opening is None:
                match = part.search(text, pos)
            else:
                match = None
                for at in opening.finditer(text, pos):
                    # A later start can end sooner (a command inside another one's flag: "sudo -`dd -if=x dd y").
                    if match and (number == len(self._parts) or at.start() >= match.end()):
                        break
                    check_time()
                    found = part.match(text, at.start())
                    if found and (match is None or found.end() < match.end()):
                        match = found
            if match is None:
                return None
            pos = match.end()
        return match


def _required_fragments(nodes, prefix: str = "") -> list[str]:
    """Short regexes that each match somewhere in any text the parsed pattern *nodes* matches.

    Read off the pattern's own parse tree (literals, ``\\b`` and ``\\s`` that cannot be skipped), so a new rule needs
    no entry anywhere. Anything not understood is left out, which only makes the rule run more often."""
    fragments, run = [], prefix
    queue = list(reversed(nodes))
    while queue:
        op, arg = queue.pop()
        if op is _sre.SUBPATTERN:
            queue.extend(reversed(arg[3]))
        elif op is _sre.LITERAL:
            run += re.escape(chr(arg))
        elif op is _sre.AT and arg is _sre.AT_BOUNDARY:
            run += r"\b"
        elif op is _sre.IN and arg == [(_sre.CATEGORY, _sre.CATEGORY_SPACE)]:
            run += r"\s"
        else:
            if op in (_sre.MAX_REPEAT, _sre.MIN_REPEAT, _sre.POSSESSIVE_REPEAT) and arg[0] >= 1:
                nested = _required_fragments(arg[2], run)  # its first round follows the run directly
                fragments += nested
                run = "" if nested else run
            elif op is _sre.BRANCH:
                choices = [_required_fragments(choice, run) for choice in arg[1]]
                if all(choices):
                    fragments.append("|".join(dict.fromkeys(max(choice, key=len) for choice in choices)))
            elif op is _sre.ASSERT:
                fragments += _required_fragments(arg[1])
            fragments.append(run)
            run = ""
    fragments.append(run)
    return [fragment for fragment in dict.fromkeys(fragments)
            if all(len(re.sub(r"\\[bs]|\\", "", choice)) >= 2 for choice in fragment.split("|"))]


class RuleTable:
    """A compiled rule list with the fragments each rule requires, worked out on first use."""

    def __init__(self, rules):
        self.rules = rules

    @functools.cached_property
    def needs(self) -> list[tuple[tuple, frozenset]]:
        # A hand-written matcher has no pattern to read, so it requires nothing and always runs.
        return [(rule, frozenset(
            re.compile(fragment, re.IGNORECASE)
            for fragment in _required_fragments(_sre_parser.parse(getattr(rule[0], "pattern", ""), RE_FLAGS))
        )) for rule in self.rules]

    @functools.cached_property
    def fragments(self) -> frozenset:
        return frozenset().union(*(needed for _, needed in self.needs))

    @functools.cached_property
    def margin(self) -> int:
        """Longer than any text a fragment can match, plus the neighbour a ``\\b`` looks at."""
        return max(_sre_parser.parse(fragment.pattern).getwidth()[1] for fragment in self.fragments) + 1


class LiveRules:
    """The rules that could match one of a series of similar texts.

    A long script can yield a thousand variants of itself that each differ from the last in one place. A
    rule cannot match before every fragment it requires has turned up, and a fragment can only turn up where a
    variant differs from one already read, so only that place is read. The last two are kept, because the raw and
    the start-marked spelling of a script take turns. Rules keep their order; the order picks the reason."""

    def __init__(self, table: RuleTable):
        self._table = table
        self._missing = table.fragments
        self._previous = ("", "")

    def for_variant(self, text: str):
        check_time()
        margin = self._table.margin
        start, end = min((_changed_span(seen, text) for seen in self._previous), key=lambda span: span[1] - span[0])
        changed = text[max(0, start - margin):end + margin]
        self._missing = frozenset(fragment for fragment in self._missing if not fragment.search(changed))
        if "\u0130" in changed:
            # The one character lowercasing turns into two (`i` and a combining dot), which can create a word
            # boundary the rules then see: near it a fragment counts as found without its boundaries.
            lowered = changed.replace("\u0130", "\u0130".lower())
            self._missing = frozenset(fragment for fragment in self._missing if not _unbounded(fragment).search(lowered))
        self._previous = (self._previous[1], text)
        for rule in [rule for rule, needed in self._table.needs if needed.isdisjoint(self._missing)]:
            yield rule
            check_time()


@functools.cache
def _unbounded(fragment: re.Pattern[str]) -> re.Pattern[str]:
    r"""*fragment* without its ``\b``: matches wherever *fragment* does, and more."""
    return re.compile(re.sub(r"\\(.)", lambda escape: "" if escape[1] == "b" else escape[0], fragment.pattern), re.IGNORECASE)


def _changed_span(old: str, new: str) -> tuple[int, int]:
    """``(start, end)`` in *new* outside which it equals *old*: a common head and a common tail."""
    shorter = min(len(old), len(new))
    low, high = 0, shorter
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if old[low:middle] == new[low:middle] else (low, middle - 1)
    start = low
    low, high = 0, shorter - start
    while low < high:
        middle = (low + high + 1) // 2
        same = old[len(old) - middle:len(old) - low] == new[len(new) - middle:len(new) - low]
        low, high = (middle, high) if same else (low, middle - 1)
    return start, len(new) - low
