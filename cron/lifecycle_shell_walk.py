"""The one walk of a shell text behind the gateway lifecycle guard's script, payload and launchctl checks (t_847cd40f).

It yields every simple command with the directories it may run in: in groups, compound commands, functions, command
and process substitutions, ``bash -c`` / ``eval`` / ``trap`` text and heredocs a shell reads. A check that needs the
commands of a text asks here; a shell form the guard does not follow is fixed here, for all three at once.

The walk cannot know whether a ``cd`` works, which branch runs or how often a loop turns, so it never claims ONE
directory: a command carries the set of those it may run in, and every function body is read, called or not."""

import re
from dataclasses import dataclass, field
from functools import cached_property
from itertools import zip_longest
from typing import Iterator, Literal, NamedTuple, Optional, Union

from approval.detection.parser_budget import check_time, memo
from cron.lifecycle_guard import (
    _ENV_ASSIGNMENT,
    _LEX_CASE_ARM_OPS,
    _LEX_COMPOUND_CLOSERS,
    _LEX_COMPOUND_OPENERS,
    _LEX_LEAD_WORDS,
    _command_string_payloads,
    _command_token_index,
    _cwd_after_cd,
    _element_span,
    _executable_name,
    _executed_command_index,
    _feeds_executor,
    _function_definition_body,
    _heredoc_receiver_executes,
    _iter_command_segments,
    _lex_shell,
    _skip_balanced,
    _words_execute,
)
from cron.lifecycle_substitutions import _local_substitution_bodies, _open_quote_start

# "not shell" (python, node, a cron prompt): read line by line for the paths and calls at the start of a command.
TextKind = Literal["shell", "not shell"]

# The directories a command may run in, the likeliest first; None is one the guard cannot name.
Dirs = tuple[Optional[str], ...]
MAX_DIRS = 16

_LOOPS = {"while", "until", "for", "select"}
_CLOSES = {"fi": {"if"}, "done": _LOOPS, "esac": {"case"}, "}": {"{"}, ")": {"("}}
_PYTHON_RE = re.compile(r"pythonw?[\d.]*")


class Command(NamedTuple):
    words: list[str]
    dirs: Dirs
    in_payload: bool = False  # inside the text of a `bash -c`, `eval` or `trap` that is itself yielded


def as_dirs(cwd: Union[Optional[str], Dirs]) -> Dirs:
    return cwd if isinstance(cwd, tuple) else (cwd,)


def dirs_after_cd(words: list[str], index: int, dirs: Dirs) -> Dirs:
    """Where the ``cd`` at *index* leads from each of *dirs* when it works."""
    return _union(tuple(_cwd_after_cd(words, index, directory) for directory in dirs))


def _union(*sets: Dirs) -> Dirs:
    """Every directory of *sets*, taken in turn so that the cap drops the unlikeliest. Past the cap the rest is a
    directory not known."""
    found = dict.fromkeys(directory for row in zip_longest(*sets, fillvalue="") for directory in row if directory != "")
    known = [directory for directory in found if directory is not None]
    return (*known[:MAX_DIRS], *([None] if None in found or len(known) > MAX_DIRS else []))


@dataclass
class _Text:
    """One lexed text. *printed_runs*: whether a shell runs what it prints; None when nothing says so either way, and
    then a heredoc body no shell is seen to read is still read line by line."""

    source: str
    in_payload: bool
    printed_runs: Optional[bool]
    tokens: list[tuple[str, str]] = field(init=False)
    raw: dict[int, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.tokens = _lex_shell(self.source, raw=self.raw)

    @cached_property
    def pipes_into_shell(self) -> bool:
        return _feeds_executor(self.source)


class _After(NamedTuple):
    """The directories after a command that worked, and after one that failed."""

    ok: Dirs
    failed: Dirs


@dataclass
class _Frame:
    """An open ``(`` or compound command (``kind`` "" for a whole text) and the list being read in it."""

    kind: str
    start: Dirs
    loop: tuple[int, int] = (0, 0)  # which loop, for the directories its last turn ended in
    branch: Dirs = ()  # where the next branch starts
    list_start: Dirs = ()
    pipeline_start: Dirs = ()
    joined_by: str = ""  # the `&&` or `||` before the current pipeline
    after: _After = _After((), ())  # of the list up to there
    own_shell: bool = False  # the pipeline has several stages, or is a coprocess: its `cd`s end with it
    negated: bool = False
    moved_to: Dirs = ()  # every directory a `cd` in it can lead to
    traps: list[Command] = field(default_factory=list)

    def begin(self, dirs: Dirs) -> Dirs:
        self.branch = self.list_start = self.pipeline_start = dirs
        return dirs

    def operator(self, value: str, dirs: Dirs, after: Optional[_After]) -> Dirs:
        """End the command before the control operator *value*; where the next one starts."""
        ok, failed = after or (dirs, dirs)
        if value in {"|", "|&"}:
            self.own_shell = True
            return self.pipeline_start
        if self.own_shell:
            ok = failed = self.pipeline_start
        if self.negated:
            ok = failed = _union(ok, failed)
        self.own_shell = self.negated = False
        self.after = _After(
            _union(ok, self.after.ok) if self.joined_by == "||" else ok,
            _union(failed, self.after.failed) if self.joined_by == "&&" else failed)
        self.joined_by = value if value in {"&&", "||"} else ""
        if self.joined_by:
            dirs = self.after.ok if value == "&&" else self.after.failed
        else:  # with `&` the whole `a && b &` ran in a shell of its own
            dirs = self.list_start = self.list_start if value == "&" else _union(*self.after)
        self.pipeline_start = dirs
        return dirs


def shell_commands(text: str, cwd: Union[Optional[str], Dirs] = None, kind: TextKind = "shell") -> list[Command]:
    """Every simple command *text* can run when it starts in *cwd* (one directory or several). Redirections are left
    out of the words."""
    return memo(_read_commands, text, as_dirs(cwd), kind)  # each check of a scan asks for the same text


def _read_commands(text: str, dirs: Dirs, kind: TextKind) -> list[Command]:
    return list(_line_commands(text, dirs)) if kind == "not shell" else _Walk(text, dirs).commands


def _line_commands(text: str, dirs: Dirs, in_payload: bool = False) -> Iterator[Command]:
    """The commands of *text* read one line at a time, with no idea of groups or quoted code."""
    for words in _iter_command_segments(text):
        yield Command(words, dirs, in_payload)
        index = _command_token_index(words)
        if index is not None and _executable_name(words[index]) == "cd":
            dirs = _union(dirs_after_cd(words, index, dirs), dirs)


class _Walk:
    """Reads the text again until the directories its loops and functions start and end in no longer grow, then once
    more for the commands. A text without a ``cd``, or without a loop or function to carry one back, is read once."""

    def __init__(self, source: str, dirs: Dirs) -> None:
        self.commands: list[Command] = []
        self._texts: dict[tuple[str, bool, Optional[bool]], _Text] = {}
        self._bodies: dict[tuple[int, int], tuple[str, _Text, int]] = {}  # (text, start) -> name, text, end
        self._called_in: dict[object, Dirs] = {}
        self._moves_to: dict[object, Dirs] = {}  # by function name, and by loop
        self._reached: dict[object, Dirs] = {"": dirs}
        self._grew = False
        self._trail: Dirs = ()  # every directory a `cd` led to since it was last cleared
        self._read_all(source, dirs)
        if "" not in self._moves_to or not (self._bodies or len(self._moves_to) > 1):
            return
        self._settle(source, dirs)
        if uncalled := {name for name, _text, _end in self._bodies.values()} - self._called_in.keys():
            self._called_in.update(dict.fromkeys(uncalled, self._reached[""]))
            self._settle(source, dirs)
        self._read_all(source, dirs)

    def _settle(self, source: str, dirs: Dirs) -> None:
        self._grew = True
        while self._grew:
            self._grew = False
            self._read(source, dirs)
            for (_text_id, start), (name, text, end) in list(self._bodies.items()):
                if name in self._called_in:
                    self._grow(self._moves_to, name, self._span(text, start, end, self._called_in[name]).moved_to)

    def _read_all(self, source: str, dirs: Dirs) -> None:
        """Read *source* for its commands, and every function body wherever something could call it: a ``trap``, a
        ``"$1"`` or a file that sources this one does not name the function here."""
        self.commands = []
        self._read(source, dirs)
        done: set[tuple[int, int]] = set()
        while todo := [body for body in self._bodies if body not in done]:
            for body in todo:
                name, text, end = self._bodies[body]
                self._exit(self._span(text, body[1], end, _union(self._called_in.get(name, ()), self._reached[""])))
            done.update(todo)

    def _grow(self, table: dict[object, Dirs], key: object, dirs: Dirs) -> None:
        known = table.get(key, ())
        if not set(dirs) <= set(known):  # what is known stays first, so a full set stays as it is
            table[key] = _union(known + dirs)
            self._grew = self._grew or table[key] != known

    def _read(
        self, source: str, dirs: Dirs, in_payload: bool = False, printed_runs: Optional[bool] = None,
        own_shell: bool = True,
    ) -> _Frame:
        """Walk *source*; its outermost frame, ended."""
        key = (source, in_payload, printed_runs)
        text = self._texts.get(key) or self._texts.setdefault(key, _Text(*key))
        last = text.raw.get(len(text.tokens) - 1)
        if last is not None and _open_quote_start(last) is not None:
            # The quote never closes, so the lexer took the rest of the text for one word.
            self.commands.extend(_line_commands(source, dirs, in_payload))
        frame = self._span(text, 0, len(text.tokens), dirs)
        if own_shell:
            self._exit(frame)
        return frame

    def _exit(self, shell: _Frame) -> None:
        """Run the traps of a shell that ends. It can end, or get the signal, anywhere it has been."""
        traps, shell.traps = shell.traps, []
        for words, _set_in, in_payload in traps:
            dirs = _union(shell.start, shell.moved_to)
            self.commands.append(Command(words, dirs, in_payload))
            for payload in _command_string_payloads(words):
                self._read(payload, dirs, in_payload=True)

    def _span(self, text: _Text, i: int, end: int, dirs: Dirs) -> _Frame:
        tokens = text.tokens
        frames = [_Frame("", dirs)]
        frames[0].begin(dirs)
        after: Optional[_After] = None  # of the compound command just closed; *dirs* is where that one started
        words: list[str] = []
        sourced: Dirs = ()  # where `source <( … )` can lead
        header = pattern = joined = False  # joined: the operator before this newline goes on to the next line
        while i < end:
            check_time()
            kind, value = tokens[i]
            i += 1
            if kind == "redir":
                if value.endswith("<<") or value.endswith("<<-"):
                    self._heredoc(text, i - 1, dirs)
                else:
                    self._substitutions(text, i, dirs, text.raw.get(i, "").startswith("<(") and (
                        text.pipes_into_shell or _heredoc_receiver_executes(tokens, i - 1)))
                i += 1  # its target
                continue
            if kind == "word" and text.raw.get(i - 1, "").startswith("<("):
                self._trail = ()
                self._substitutions(text, i - 1, dirs, _runs_what_it_reads(words) or text.pipes_into_shell)
                sourced = self._trail
            elif kind == "word":
                self._substitutions(text, i - 1, dirs, names_command := all(map(_ENV_ASSIGNMENT.match, words)))
                sourced = () if names_command else sourced
            if pattern:  # a case arm's patterns, up to its `)`
                if (kind, value) == ("word", "esac"):
                    pattern = False
                    dirs, after = self._close(frames, "esac", dirs, after)
                pattern = pattern and (kind, value) != ("op", ")")
                continue
            if kind == "op" and value == "(" and words and words[-1].endswith("="):
                while i < end and tokens[i] != ("op", ")"):  # an array's items are not commands
                    self._substitutions(text, i, dirs)
                    i += 1
                i += 1
                continue
            if kind == "op":
                if words:
                    after = self._command(words, dirs, frames[-1], text.in_payload, sourced)
                    words, joined = [], False
                if value == "\n" and joined:
                    continue
                header, joined = False, value in {"&&", "||", "|", "|&"}
                if value == "(":
                    frames.append(_Frame("(", dirs))
                    frames[-1].begin(dirs)
                    after = None
                elif value == ")":
                    dirs, after = self._close(frames, ")", dirs, after)
                else:
                    dirs, after = frames[-1].operator(value, dirs, after), None
                    if value in _LEX_CASE_ARM_OPS and frames[-1].kind == "case":
                        pattern = True
                        dirs = frames[-1].begin(_union(frames[-1].branch, () if value == ";;" else dirs))
                continue
            if header:  # `for x in a b`, `case x in`
                if value == "in" and frames[-1].kind == "case":
                    header, pattern = False, True
                continue
            joined = False
            if not words:
                body = _function_definition_body(tokens, i - 1)
                if body is not None and body < end and _opens_compound(tokens[body]):
                    name = tokens[i][1] if value == "function" else value
                    i = _element_span(tokens, body)[1]
                    self._bodies[id(text), body] = name, text, i
                    continue
                if value in _LEX_COMPOUND_OPENERS:
                    frames.append(_Frame(value, dirs, loop=(id(text), i)))
                    if value in _LOOPS:  # a turn can start where the last one ended
                        dirs = _union(dirs, self._moves_to.get(frames[-1].loop, ()))
                    frames[-1].begin(dirs)
                    after = None
                    header = value in {"for", "select", "case"}
                    continue
                if value in _LEX_COMPOUND_CLOSERS:
                    dirs, after = self._close(frames, value, dirs, after)
                    continue
                if value == "coproc":
                    frames[-1].own_shell = True
                    i += i + 1 < end and tokens[i][0] == "word" and _opens_compound(tokens[i + 1])  # its name
                    continue
                if value in _LEX_LEAD_WORDS:
                    frames[-1].negated = frames[-1].negated or value == "!"
                    if value == "then":
                        frames[-1].branch = dirs
                    elif value in {"else", "elif"}:
                        dirs = frames[-1].begin(frames[-1].branch)
                    i += value == "time" and tokens[i:i + 1] == [("word", "-p")]
                    continue
            words.append(value)
        if words:
            after = self._command(words, dirs, frames[-1], text.in_payload, sourced)
        while len(frames) > 1:  # left open: the text was cut, or is no shell
            dirs, after = self._leave(frames, dirs, after)
        frames[0].operator(";", dirs, after)
        return frames[0]

    def _close(
        self, frames: list[_Frame], closer: str, dirs: Dirs, after: Optional[_After],
    ) -> tuple[Dirs, Optional[_After]]:
        """End the innermost command *closer* can end, and what is left open in it."""
        at = next((k for k in range(len(frames) - 1, 0, -1) if frames[k].kind in _CLOSES[closer]), None)
        while at is not None and len(frames) > at:  # None: nothing it closes is open
            dirs, after = self._leave(frames, dirs, after)
        return dirs, after

    def _leave(self, frames: list[_Frame], dirs: Dirs, after: Optional[_After]) -> tuple[Dirs, _After]:
        """End the innermost frame; where it started (its redirections are opened there) and where it can end."""
        frame = frames.pop()
        frame.operator(";", dirs, after)
        if frame.kind == "(":
            self._exit(frame)
            return frame.start, _After(frame.start, frame.start)
        frames[-1].moved_to = _union(frames[-1].moved_to + frame.moved_to)
        frames[-1].traps += frame.traps
        if frame.kind == "{":
            return frame.start, frame.after
        if frame.kind in _LOOPS:
            self._grow(self._moves_to, frame.loop, frame.moved_to)
        ends = _union(frame.start, frame.moved_to)  # a `break` or `return` leaves from anywhere in it
        return frame.start, _After(ends, ends)

    def _command(self, words: list[str], dirs: Dirs, frame: _Frame, in_payload: bool, sourced: Dirs) -> _After:
        """Record one command and walk the shell text it runs; the directories after it."""
        self._grow(self._reached, "", dirs)
        index = _command_token_index(words)
        name = "" if index is None else _executable_name(words[index])
        if name == "trap":  # read when its shell ends: only then are its directory and its functions settled
            frame.traps.append(Command(words, dirs, in_payload))
            return _After(dirs, dirs)
        self.commands.append(Command(words, dirs, in_payload))
        if index is None:
            return _After(dirs, dirs)
        runs = _executed_command_index(words)
        if runs is not None and words[runs] == "cd":
            moved = dirs_after_cd(words, runs, dirs)
            if None in moved:  # `cd -` goes back to one of them
                moved = _union(self._reached[""] + moved)
            self._moves(frame, moved)
            return _After(moved if runs == index else _union(moved, dirs), dirs)
        ends = dirs
        if name in {"source", "."}:
            self._moves(frame, sourced)
            ends = _union(dirs, sourced)
        for payload in _command_string_payloads(words):
            inner = self._read(payload, dirs, in_payload=True, own_shell=name != "eval")
            if name == "eval":
                self._moves(frame, inner.moved_to)
                frame.traps += inner.traps
                ends = _union(*inner.after, inner.moved_to)
        if any(words[index] == function for function, _text, _end in self._bodies.values()):
            self._grow(self._called_in, words[index], dirs)
            moved = self._moves_to.get(words[index], ())
            self._moves(frame, moved)
            ends = _union(dirs, moved)  # it can `return` from anywhere in it
        return _After(ends, ends)

    def _moves(self, frame: _Frame, dirs: Dirs) -> None:
        if dirs:
            self._trail = _union(self._trail + dirs)
            frame.moved_to = _union(frame.moved_to + dirs)
            self._grow(self._reached, "", dirs)
            self._grow(self._moves_to, "", dirs)

    def _substitutions(self, text: _Text, index: int, dirs: Dirs, printed_runs: bool = False) -> None:
        """Walk what the word at *index* runs. *printed_runs*: a shell runs what that prints, so heredocs in it too."""
        raw = text.raw.get(index, "")
        printed_runs = printed_runs or text.printed_runs is True
        if raw.startswith(("<(", ">(")):
            self._read(raw[2:-1], dirs, text.in_payload, printed_runs)
        elif "$(" in raw or "`" in raw:
            self._read_bodies(_local_substitution_bodies(raw), dirs, text, printed_runs or text.in_payload)

    def _read_bodies(self, bodies: list[str], dirs: Dirs, text: _Text, printed_runs: bool) -> None:
        for body in bodies:
            if body.startswith("(") and _skip_balanced(body, 0) == len(body):  # `$(( … ))`
                self._read_bodies(_local_substitution_bodies(body), dirs, text, printed_runs)
            else:
                self._read(body, dirs, text.in_payload, printed_runs)

    def _heredoc(self, text: _Text, index: int, dirs: Dirs) -> None:
        body, delimiter = text.raw.get(index, ""), text.raw.get(index + 1, "")
        if text.tokens[index][1].endswith("<<<"):
            self._substitutions(text, index + 1, dirs)
            return
        if not body.strip():
            return
        if text.printed_runs or text.pipes_into_shell or _heredoc_receiver_executes(text.tokens, index):
            self._read(body, dirs, text.in_payload)
            return
        if not re.search(r"[\\'\"]", delimiter):  # the shell expands the body itself
            self._read_bodies(_local_substitution_bodies(body, quotes=False), dirs, text, printed_runs=False)
        if text.printed_runs is None:
            self.commands.extend(_line_commands(body, dirs, text.in_payload))


def _opens_compound(token: tuple[str, str]) -> bool:
    return token == ("op", "(") or token[0] == "word" and (
        token[1] in _LEX_COMPOUND_OPENERS or token[1].startswith(("((", "[[")))


def _runs_what_it_reads(words: list[str]) -> bool:
    """`source`, `bash`, `eval`, … and not python, whose text is not shell."""
    index = _executed_command_index(words)
    python = index is not None and _PYTHON_RE.fullmatch(_executable_name(words[index]).lower())
    return index is not None and not python and _words_execute(words)
