"""Commands behind a shell reserved word or in a function body, for the gateway lifecycle guard's script walk (t_97bbc70e).

The walk reads the first word of each command. In ``{ bash x.sh; }``, ``if true; then bash x.sh; fi`` or
``f() { bash x.sh; }; f`` that word is ``{`` or ``then``, so ``x.sh`` was never read."""

import re
from typing import Iterable, Iterator

from approval.detection.parser_budget import check_time

_CONTROL_CHARS = frozenset(";&|()")
_LEAD_WORDS = frozenset({"{", "if", "then", "elif", "else", "while", "until", "do", "!", "time", "coproc"})
_CLOSING_WORDS = frozenset({"}", "fi", "done", "esac"})
_NAME_RE = re.compile(r"[^\s;&|()<>`$\"'{}=]+")

_Command = list[str]


class _Groups:
    """The commands of one text, sorted into those that run and the bodies of the functions it defines."""

    def __init__(self) -> None:
        self.running: list[_Command] = []
        self.functions: dict[str, list[_Command]] = {}
        self.found = False
        self._depth = 0
        self._open: list[tuple[str, int]] = []  # function bodies being read, with the depth of their `{`
        self._defining: str | None = None  # a function whose `{` comes next
        self._controls = ""  # operators since the last command
        self._last: _Command = []

    def add_control(self, operator: str) -> None:
        self._controls += operator
        if self._controls != "()":
            self._defining = None
        elif self._defining is None and len(self._last) == 1 and _NAME_RE.fullmatch(self._last[0]):
            self._defining = self._last[0]
            self._commands().pop()  # `f` in `f() {` is a definition, not a call

    def add_command(self, segment: _Command) -> None:
        self._controls = ""
        words = self._after_reserved_words(segment)
        self.found |= len(words) != len(segment)
        self._last = words
        if words:
            self._defining = None
            self._commands().append(words)

    def _commands(self) -> list[_Command]:
        return self.functions.setdefault(self._open[-1][0], []) if self._open else self.running

    def _after_reserved_words(self, words: _Command) -> _Command:
        closed = False
        while words:
            word = words[0]
            if word in _CLOSING_WORDS:
                closed = True
                if word == "}":
                    self._close_brace()
            elif closed:
                return []  # only redirections follow a closing word
            elif word == "function" and len(words) > 1:
                self._defining = words[1]
                words = words[1:]
            elif word not in _LEAD_WORDS:
                return words
            elif word == "{":
                self._open_brace()
            elif (word == "time" and words[1:2] == ["-p"]) or (word == "coproc" and words[2:3] == ["{"]):
                words = words[1:]
            words = words[1:]
        return words

    def _open_brace(self) -> None:
        self._depth += 1
        if self._defining is not None:
            self._open.append((self._defining, self._depth))
            self._defining = None

    def _close_brace(self) -> None:
        if self._open and self._open[-1][1] == self._depth:
            self._open.pop()
        self._depth = max(0, self._depth - 1)


def grouped_commands(segments: Iterable[_Command]) -> list[_Command]:
    """The commands that run in a text split into *segments* (control operators kept), without the reserved words before
    them. A function's body stands where a running command first names the function, in any word (``x="$(f)"``,
    ``trap f EXIT``); a function nothing names is left out. Empty when the text has no reserved word to remove."""
    groups = _Groups()
    for segment in segments:
        check_time()
        if len(segment) == 1 and segment[0] and set(segment[0]) <= _CONTROL_CHARS:
            groups.add_control(segment[0])
        else:
            groups.add_command(segment)
    return list(_in_running_order(groups)) if groups.found else []


def _in_running_order(groups: _Groups) -> Iterator[_Command]:
    pending = [iter(groups.running)]
    while pending:
        words = next(pending[-1], None)
        if words is None:
            pending.pop()
            continue
        yield words
        if groups.functions:
            named = dict.fromkeys(name for word in words for name in _NAME_RE.findall(word) if name in groups.functions)
            pending.extend(iter(groups.functions.pop(name)) for name in reversed(named))
