"""The one walk of a shell text behind the gateway lifecycle guard's script, payload and launchctl checks (t_847cd40f).

It yields every simple command with the directory it runs in: in groups, compound commands, called functions, command
and process substitutions, ``bash -c`` / ``eval`` / ``trap`` text and heredocs a shell reads. A check that needs the
commands of a text asks here; a shell form the guard does not follow is fixed here, for all three at once."""

import re
from dataclasses import dataclass, field
from typing import Iterator, Literal, NamedTuple, Optional

from approval.detection.parser_budget import check_time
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
    _feeds_executor,
    _function_definition_body,
    _heredoc_receiver_executes,
    _iter_command_segments,
    _lex_shell,
    _skip_balanced,
)
from cron.lifecycle_substitutions import _local_substitution_bodies, _open_quote_start

# "file": other text can call the functions it defines, so their bodies are read even when nothing here names them.
# "not shell" (python, node, a cron prompt): read line by line for the paths and calls at the start of a command.
TextKind = Literal["command", "file", "not shell"]

_Cwd = Optional[str]
_NAME_RE = re.compile(r"[^\s;&|()<>`$\"'{}=]+")
_CLOSES = {"fi": {"if"}, "done": {"while", "until", "for", "select"}, "esac": {"case"}, "}": {"{"}, ")": {"("}}


class Command(NamedTuple):
    words: list[str]
    cwd: _Cwd
    in_payload: bool = False  # inside the text of a `bash -c`, `eval` or `trap` that is itself yielded


@dataclass
class _Text:
    """One lexed text. *data_runs*: a heredoc body no shell is seen to read may still run, so its lines are read."""

    source: str
    in_payload: bool
    data_runs: bool
    tokens: list[tuple[str, str]] = field(init=False)
    raw: dict[int, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.tokens = _lex_shell(self.source, raw=self.raw)


@dataclass
class _Frame:
    """An open ``(`` or compound command (``kind`` "" for the text itself) and the directories its list goes back to."""

    kind: str
    opened: _Cwd
    list_start: _Cwd
    pipeline_start: _Cwd
    own_shell: bool = False  # the pipeline has several stages, or is a coprocess: its `cd`s end with it

    def end_pipeline(self, cwd: _Cwd) -> _Cwd:
        self.pipeline_start = self.pipeline_start if self.own_shell else cwd
        self.own_shell = False
        return self.pipeline_start

    def end_list(self, cwd: _Cwd) -> _Cwd:
        self.list_start = self.pipeline_start = cwd
        return cwd


def shell_commands(text: str, cwd: _Cwd = None, kind: TextKind = "command") -> list[Command]:
    """Every simple command *text* runs when it starts in *cwd*, in order. Redirections are left out of the words."""
    if kind == "not shell":
        return list(_line_commands(text, cwd))
    walk = _Walk()
    walk.read(text, cwd)
    walk.finish(cwd, every_function=kind == "file")
    return walk.commands


def _line_commands(text: str, cwd: _Cwd, in_payload: bool = False) -> Iterator[Command]:
    """The commands of *text* read one line at a time, with no idea of groups or quoted code."""
    for words in _iter_command_segments(text):
        yield Command(words, cwd, in_payload)
        index = _command_token_index(words)
        if index is not None and _executable_name(words[index]) == "cd":
            cwd = _cwd_after_cd(words, index, cwd)


class _Walk:
    def __init__(self) -> None:
        self.commands: list[Command] = []
        self._functions: dict[str, list[tuple[_Text, int, int]]] = {}
        self._called: dict[tuple[str, int, _Cwd], _Cwd] = {}  # (name, bodies known, directory) -> directory after
        self._running: list[str] = []
        self._traps: list[Command] = []
        self._end: _Cwd = None

    def read(self, source: str, cwd: _Cwd, in_payload: bool = False, data_runs: bool = True) -> _Cwd:
        """Walk *source*; the directory it ends in."""
        text = _Text(source, in_payload, data_runs)
        last = text.raw.get(len(text.tokens) - 1)
        if last is not None and _open_quote_start(last) is not None:
            # The quote never closes, so the lexer took the rest of the text for one word.
            self.commands.extend(_line_commands(source, cwd, in_payload))
        self._end = self._span(text, 0, len(text.tokens), cwd)
        return self._end

    def finish(self, cwd: _Cwd, every_function: bool) -> None:
        end = self._end
        for trap in list(self._traps):  # it runs where the text has got to by then
            if trap.cwd != end:
                self._command(trap.words, end, trap.in_payload)
        while every_function and (names := self._functions.keys() - {name for name, _count, _cwd in self._called}):
            for name in sorted(names):
                self._call(name, cwd)

    def _span(self, text: _Text, i: int, end: int, cwd: _Cwd) -> _Cwd:
        tokens = text.tokens
        frames = [_Frame("", cwd, cwd, cwd)]
        words: list[str] = []
        header = pattern = joined = False  # joined: the operator before this newline goes on to the next line
        while i < end:
            check_time()
            kind, value = tokens[i]
            i += 1
            if kind == "redir":
                if value.endswith(("<<", "<<-")):
                    self._heredoc(text, i - 1, cwd)
                else:
                    self._substitutions(text, i, cwd)
                i += 1  # its target
                continue
            if kind == "word":
                self._substitutions(text, i - 1, cwd, names_command=all(map(_ENV_ASSIGNMENT.match, words)))
            if pattern:  # a case arm's patterns, up to its `)`
                if (kind, value) == ("word", "esac"):
                    pattern = False
                    cwd = _close(frames, "esac", cwd)
                pattern = pattern and (kind, value) != ("op", ")")
                continue
            if kind == "op" and value == "(" and words and words[-1].endswith("="):
                while i < end and tokens[i] != ("op", ")"):  # an array's items are not commands
                    self._substitutions(text, i, cwd)
                    i += 1
                i += 1
                continue
            if kind == "op":
                if words:
                    cwd = self._command(words, cwd, text.in_payload)
                    words, joined = [], False
                if value == "\n" and joined:
                    continue
                header, joined = False, value in {"&&", "||", "|", "|&"}
                pattern = value in _LEX_CASE_ARM_OPS and frames[-1].kind == "case"
                cwd = _operator(frames, value, cwd)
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
                    self._functions.setdefault(name, []).append((text, body, i))
                    continue
                if value in _LEX_COMPOUND_OPENERS:
                    frames.append(_Frame(value, cwd, cwd, cwd))
                    header = value in {"for", "select", "case"}
                    continue
                if value in _LEX_COMPOUND_CLOSERS:
                    cwd = _close(frames, value, cwd)
                    continue
                if value == "coproc":
                    frames[-1].own_shell = True
                    i += i + 1 < end and tokens[i][0] == "word" and _opens_compound(tokens[i + 1])  # its name
                    continue
                if value in _LEX_LEAD_WORDS:
                    i += value == "time" and tokens[i:i + 1] == [("word", "-p")]
                    continue
            words.append(value)
        if words:
            cwd = self._command(words, cwd, text.in_payload)
        return frames[0].end_pipeline(cwd) if len(frames) == 1 else cwd

    def _command(self, words: list[str], cwd: _Cwd, in_payload: bool) -> _Cwd:
        """Record one command and walk the shell text it runs; the directory after it."""
        self.commands.append(Command(words, cwd, in_payload))
        index = _command_token_index(words)
        if index is None:
            return cwd
        name, after = _executable_name(words[index]), cwd
        if name == "cd":
            return _cwd_after_cd(words, index, cwd)
        if name == "trap":
            self._traps.append(Command(words, cwd, in_payload))
        for payload in _command_string_payloads(words):
            ended = self.read(payload, cwd, in_payload=True)
            after = ended if name == "eval" else after
        # Any word can name a function that then runs: `trap f EXIT`, `time f`, `xargs f`.
        for called in dict.fromkeys(name for word in words for name in _NAME_RE.findall(word)):
            if called in self._functions and called not in self._running:
                ended = self._call(called, cwd)
                after = ended if called == words[index] else after
        return after

    def _call(self, name: str, cwd: _Cwd) -> _Cwd:
        bodies = list(self._functions[name])
        key = (name, len(bodies), cwd)
        if key not in self._called:
            self._called[key] = after = cwd
            self._running.append(name)
            for text, start, end in bodies:
                after = self._span(text, start, end, cwd)
            self._running.pop()
            self._called[key] = after
        return self._called[key]

    def _substitutions(self, text: _Text, index: int, cwd: _Cwd, names_command: bool = False) -> None:
        """Walk what the word at *index* runs. *names_command*: what it prints is a command here, so that may run too."""
        raw = text.raw.get(index, "")
        if raw.startswith(("<(", ">(")):
            self.read(raw[2:-1], cwd, text.in_payload, data_runs=False)
        elif "$(" in raw or "`" in raw:
            self._bodies(_local_substitution_bodies(raw), cwd, text, names_command or text.in_payload)

    def _bodies(self, bodies: list[str], cwd: _Cwd, text: _Text, data_runs: bool) -> None:
        for body in bodies:
            if body.startswith("(") and _skip_balanced(body, 0) == len(body):  # `$(( … ))`
                self._bodies(_local_substitution_bodies(body), cwd, text, data_runs)
            else:
                self.read(body, cwd, text.in_payload, data_runs)

    def _heredoc(self, text: _Text, index: int, cwd: _Cwd) -> None:
        body, delimiter = text.raw.get(index, ""), text.raw.get(index + 1, "")
        if not body.strip():
            return
        if _heredoc_receiver_executes(text.tokens, index) or _feeds_executor(text.source):
            self.read(body, cwd, text.in_payload)
            return
        if not re.search(r"[\\'\"]", delimiter):  # the shell expands the body itself
            self._bodies(_local_substitution_bodies(body, quotes=False), cwd, text, data_runs=False)
        if text.data_runs:
            self.commands.extend(_line_commands(body, cwd, text.in_payload))


def _opens_compound(token: tuple[str, str]) -> bool:
    return token == ("op", "(") or token[0] == "word" and (
        token[1] in _LEX_COMPOUND_OPENERS or token[1].startswith(("((", "[[")))


def _operator(frames: list[_Frame], value: str, cwd: _Cwd) -> _Cwd:
    """The directory after the control operator *value*."""
    frame = frames[-1]
    if value == "(":
        frames.append(_Frame("(", cwd, cwd, cwd))
        return cwd
    if value == ")":
        return _close(frames, ")", cwd)
    if value in {"|", "|&"}:
        frame.own_shell = True
        return frame.pipeline_start
    cwd = frame.end_pipeline(cwd)
    if value == "&":  # the whole `a && b &` ran in a shell of its own
        return frame.end_list(frame.list_start)
    return cwd if value in {"&&", "||"} else frame.end_list(cwd)


def _close(frames: list[_Frame], closer: str, cwd: _Cwd) -> _Cwd:
    """End the innermost command *closer* can end, and what is left open in it; the directory after it."""
    at = next((k for k in range(len(frames) - 1, 0, -1) if frames[k].kind in _CLOSES[closer]), None)
    if at is None:
        return cwd  # nothing it closes is open: not a construct the shell would run
    cwd = frames[at].opened if closer == ")" else frames[-1].end_pipeline(cwd)
    del frames[at:]
    return cwd

