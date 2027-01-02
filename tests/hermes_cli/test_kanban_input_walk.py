"""Every ``hermes kanban`` verb and its input options (``-``, ``@-``, a file), with the board here and with it away.

The rule: a call reads its stdin and its files only when the verb itself reads them for exactly those arguments, wherever
the board is; the answer is the same in both places. The first test finds the options by running every
argument of every verb the parser has, so one added later is walked without being named here, and fails until it is in
``CALLS``, which the comparison below runs.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import SimpleQueue

import pytest

from tests.hermes_cli import test_kanban_coordinator as _rig
from hermes_cli import kanban
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_verb_input as kvi
from hermes_cli.kanban_host_forms import stays_here

pytestmark = pytest.mark.platforms("posix")      # a /bin/sh stand-in for ssh, a FIFO

hosts, REMOTE_CMD = _rig.hosts, _rig.REMOTE_CMD       # the fixture: two kanban homes, and the command that reaches one
FACTS = json.dumps({"batch_id": "piped"})
# verb -> (its call without an input option, {input option: (what else the call needs, a good input)}). CARD is a card id.
CALLS: dict = {
    "create": (["--board", "default", "create", "made", "--why"], {"--body-file": ([], "text")}),
    "comment": (["comment", "CARD", "--why"], {"--body-file": ([], "text")}),
    "edit": (["edit", "CARD"], {"--body-file": ([], "text")}),
    "update": (["update", "CARD"], {"--body-file": ([], "text")}),
    "block": (["block", "CARD", "--why"], {"--body-file": ([], "text")}),
    "complete": (["complete", "CARD", "--why"], {"--body-file": ([], "text"), "--json": (["--body", "done"], FACTS)}),
    "request-review": (["request-review", "CARD", "--why"],
                       {"--body-file": ([], "text"), "--json": (["--body", "done"], FACTS)}),
    "request-changes": (["request-changes", "CARD", "--why"], {
        "--body-file": (["--finding", "one", "--lens", "all=done"], "text"),
        "--json": (["--body", "fix", "--finding", "one", "--lens", "all=done"], FACTS),
        "--coverage": (["--body", "fix", "--finding", "one", "--lens", "all=done"], FACTS)}),
}
# verb -> {argument that names a file and never stdin: what else the call needs}
FILE_ONLY: dict = {"attach": {"path": []}, "allocation": {"--gate": ["--fleet"]}}


class _Read(BaseException):
    """The verb read its stdin."""


class _Probe(io.TextIOBase):
    encoding, errors = "utf-8", "strict"

    def read(self, *_a):
        raise _Read

    readline = read

    @property
    def buffer(self):
        raise _Read

    def isatty(self) -> bool:
        return False


def _verbs(parser: argparse.ArgumentParser, path: tuple = ()) -> Iterator[tuple[tuple, argparse.ArgumentParser]]:
    """``(words of the verb, its parser)`` for every verb and sub-verb."""
    nested = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if path and not nested:
        yield path, parser
    for action in nested:
        for name, sub in action.choices.items():
            yield from _verbs(sub, (*path, name))


def _value(action: argparse.Action, card: str) -> str:
    if action.choices:
        return str(next(iter(action.choices)))
    if action.type is not None:
        return "1"
    return card if "task" in action.dest or action.dest in ("parent_id", "child_id") else "x"


def _calls_with(path: tuple, parser: argparse.ArgumentParser, card: str, token: str) -> Iterator[tuple[str, list]]:
    """``(name, argv)``: the verb's smallest call with ``token`` as the value of one free-text argument, for each."""
    actions = [a for a in parser._actions if a.nargs != 0 and a.dest != "help"]
    required = [a for a in actions if a.required]
    for free in (a for a in actions if not a.choices and a.type is None):
        name = free.option_strings[-1] if free.option_strings else free.dest
        extra = CALLS.get(path[0], ([], {}))[1].get(name, ([], ""))[0] or FILE_ONLY.get(path[0], {}).get(name, [])
        flags, words = list(extra), []
        for action in dict.fromkeys([*required, free]):
            value = token if action is free else _value(action, card)
            if action.option_strings:
                flags += [f"{action.option_strings[-1]}={value}"]
            else:
                words.append(value)
        yield name, ["--board", "default", *path, *flags, "--", *words] if words else ["--board", "default", *path, *flags]


_parse = functools.cache(lambda: kanban._slash_parser()[0])      # built once: the walk parses hundreds of calls


def _run_here(argv: list) -> bool:
    """Whether the call reads its stdin, with the board on this computer."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            kanban.kanban_command(_parse().parse_args(argv))
        except _Read:
            return True
        except (SystemExit, argparse.ArgumentError, Exception):  # noqa: BLE001  (what it answers is not asked here)
            pass
    return False


def _stays(path: tuple, parser: argparse.ArgumentParser, card: str) -> bool:
    """Whether no call of this verb or sub-verb is sent to the board's home."""
    forms = []
    for _name, argv in _calls_with(path, parser, card, "x"):
        with contextlib.suppress(SystemExit, argparse.ArgumentError), contextlib.redirect_stderr(io.StringIO()):
            forms.append(stays_here(_parse().parse_args(argv)))
    return bool(forms) and all(forms)


def _card() -> str:
    with kbc.connect_closing() as conn:
        return kb.create_task(conn, title="walked", assignee="alpha")


_opened: list = []
_watching = False


def _audit(event: str, args: tuple) -> None:
    if _watching and event == "open" and isinstance(args[0], (str, os.PathLike)):
        _opened.append(os.fspath(args[0]))


@pytest.fixture(scope="module", autouse=True)
def _hook():
    sys.addaudithook(_audit)


@pytest.mark.slow_test(180, reason="runs the verb once per option and input form; `create` has about 60 options")
@pytest.mark.parametrize("verb", sorted(kco.FORWARDED_VERBS))
def test_every_option_that_reads_an_input_is_in_calls(hosts, tmp_path, monkeypatch, verb):
    global _watching
    hosts("b")
    monkeypatch.setattr(sys, "stdin", _Probe())
    note = tmp_path / "note.json"
    note.write_text(FACTS)
    covered, card = set(CALLS.get(verb, ([], {}))[1]), _card()
    reads, opens, declared, files = set(), set(), set(), set()
    parsers = [(path, parser) for path, parser in _verbs(_parse()) if path[0] == verb]
    assert parsers
    for path, parser in parsers:
        if _stays(path, parser, card):      # a form that is not sent reads what it names where it runs
            continue
        declared |= {(a.option_strings or [a.dest])[-1] for a in parser._actions if "stdin" in f"{a.help} {a.metavar}"}
        files |= {a.option_strings[-1] for a in parser._actions if a.option_strings and "PATH" in str(a.metavar)}
        reads |= {name for name, argv in _calls_with(path, parser, card, "-") if _run_here(argv)}
        for token in (str(note), f"@{note}"):
            for name, argv in _calls_with(path, parser, card, token):
                _opened.clear()
                _watching = True
                try:
                    _run_here(argv)
                finally:
                    _watching = False
                if str(note) in _opened:
                    opens.add(name)
                    assert token in kco._named_files(_parse().parse_args(argv)).values(), f"not sent with the call: {argv}"
    assert declared <= reads, f"say in CALLS what else {declared - reads} need to read stdin"
    assert files <= opens, f"say in CALLS what else {files - opens} need to read their file"
    assert reads == covered, f"add {reads - covered} of `{verb}` to CALLS"
    assert opens == (covered or set(FILE_ONLY.get(verb, ())))


def test_a_verb_that_is_not_sent_reads_nothing(hosts, monkeypatch, capsys):
    a = hosts("a")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    monkeypatch.setattr(sys, "stdin", _Probe())
    for path, parser in _verbs(_parse()):
        if path[0] in kco.FORWARDED_VERBS | kco.LOCAL_VERBS | kco.ASKING_VERBS | {"coordinator"} or (
                tuple(path[:2]) == ("comment-archive", "whole")):      # runs here on two files: it opens no board
            continue
        for _name, argv in _calls_with(path, parser, "t_00000000", "-"):
            with contextlib.suppress(argparse.ArgumentError, SystemExit):
                assert kco.kanban_entry(_parse().parse_args(argv)) == 1, argv
    assert "is not sent there" in capsys.readouterr().err


@pytest.mark.parametrize("verb", CALLS)
def test_a_slash_never_reads_the_process_stdin(hosts, monkeypatch, verb):
    """In a gateway or the CLI, stdin is that process's own."""
    hosts("b")
    monkeypatch.setattr(sys, "stdin", _Probe())
    card, (call, options) = _card(), CALLS[verb]
    for option, (extra, _good) in options.items():
        answer = kanban.run_slash(" ".join([card if w == "CARD" else w for w in call] + extra + [option, "-"]))
        assert "not available from /kanban" in answer, answer


SILENT, CLOSED = object(), object()     # a stdin that stays open and never says anything; none at all


def _ask(argv: list, stdin, env: dict) -> tuple[int, str, str]:
    """The call's exit code, stdout and stderr. One that waits for a silent stdin fails the test."""
    command = [sys.executable, "-m", "hermes_cli.main", "kanban", *argv]
    if stdin is CLOSED:
        command = ["/bin/sh", "-c", 'exec "$@" <&-', "sh", *command]
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, tempfile.TemporaryFile("w+", encoding="utf-8") as err:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err, env=env)
        try:
            if isinstance(stdin, str):
                proc.stdin.write(stdin.encode())
                proc.stdin.close()
            code = proc.wait(90)
        except subprocess.TimeoutExpired:
            return -1, "", f"waited: {argv}"
        finally:
            proc.kill()
            proc.wait()
            if not proc.stdin.closed:
                proc.stdin.close()
        out.seek(0)
        err.seek(0)
        return code, out.read(), err.read()


def _asked(verb: str, card: str, tmp_path: Path) -> Iterator[tuple[list, object, str]]:
    """``(argv, stdin, what the answer says)`` of the calls of one verb; "" where only the two answers are compared."""
    base, options = CALLS[verb]
    base = [card if word == "CARD" else word for word in base]
    pipe, empty = tmp_path / "pipe", tmp_path / "empty.md"
    os.mkfifo(pipe)                         # nobody writes to it: opening it waits for ever
    empty.write_bytes(b"\xef\xbb\xbf")      # decodes to an empty text
    for option, (extra, good) in options.items():
        tokens = ["-"] if option == "--body-file" else list(kvi.STDIN_TOKENS)
        file = str if option == "--body-file" else "@{}".format
        for token in tokens:
            yield [*base, *extra, option, token], good, ""
            yield [*base, *extra, option, token], CLOSED, "stdin is closed"
            yield ["--board", "nowhere", *base[2 * (base[0] == "--board"):], *extra, option, token], SILENT, "nowhere"
        (tmp_path / "good").write_text(good)
        yield [*base, *extra, option, file(tmp_path / "good")], SILENT, ""
        yield [*base, *extra, option, file(tmp_path / "missing")], SILENT, "No such file or directory"
        # refused by its arguments: before stdin is waited for or a file opened
        for token in (*tokens, file(pipe)):
            if option == "--body-file":
                yield [*base, *extra, "--body", "again", option, token], SILENT, \
                    "mutually exclusive" if verb in ("create", "edit", "update") else "text given twice"
            else:
                other = "--json" if option == "--coverage" else "--coverage" if verb == "request-changes" else "--metadata"
                yield [*base, *extra, other, "{}", option, token], SILENT, "are the same input; pass one"
        if option != "--body-file":
            yield [*base, "--body-file", "-", option, "-"], SILENT, "both name stdin"
            # refused by the other input: before stdin is waited for
            beside = [*base, *extra[2:], "--body-file", "-", option]        # `extra` without its --body
            yield [*beside, file(tmp_path / "missing")], SILENT, "No such file or directory"
            yield [*beside, file(empty)], SILENT, "is not valid JSON"
            yield [*beside, file(tmp_path / "good")], "text", "piped" if verb == "request-changes" else ""
    if verb == "request-changes":
        for option in ("--json", "--coverage"):
            for token in ("-", f"@{pipe}"):
                yield [*base, option, token], SILENT, "reason: missing"
                yield [*base, "--body", "fix", "--lens", "x", option, token], SILENT, "want NAME=STATE"
        yield [*base, "--body-file", str(empty), "--json", "-"], SILENT, "reason: missing"


# `update` is `edit` by another name, and the live-system guard stops every command that has the word `update` in it.
@pytest.mark.slow_test(180, reason="each call is two hermes processes, and one more behind the ssh stand-in")
@pytest.mark.parametrize("verb", [verb for verb in CALLS if verb != "update"])
def test_the_answer_is_the_same_with_the_board_away(hosts, tmp_path, verb):
    assert kanban._HANDLERS["update"] is kanban._HANDLERS["edit"]
    a = hosts("a")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    away = dict(os.environ)
    hosts("b")
    here, card = dict(os.environ), _card()
    with ThreadPoolExecutor(6) as pool:
        asked = [(argv, said, pool.submit(_ask, argv, stdin, here), pool.submit(_ask, argv, stdin, away))
                 for argv, stdin, said in _asked(verb, card, tmp_path)]
        for argv, said, at_home, forwarded in asked:
            assert at_home.result()[0] >= 0 and said in "".join(at_home.result()[1:]), (argv, at_home.result())
            assert forwarded.result() == at_home.result(), argv


def _away(hosts) -> tuple[dict, dict, str]:
    """``(environment with the board here, with it away, a card)``."""
    a = hosts("a")
    kco.write_pointer(a, kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd=REMOTE_CMD, epoch=1))
    away = dict(os.environ)
    hosts("b")
    return dict(os.environ), away, _card()


def _piped(argv: list, env: dict, data: bytes) -> bytes:
    """What a call leaves of its stdin for the next command of the same pipe."""
    command = [sys.executable, "-m", "hermes_cli.main", "kanban", *argv]
    return subprocess.run(["/bin/sh", "-c", '"$@" >/dev/null 2>&1; exec cat', "sh", *command], input=data, env=env,
                          stdout=subprocess.PIPE, timeout=120, check=False).stdout


def test_a_stdin_the_verb_does_not_read_is_left_for_the_next_command(hosts):
    here, away, card = _away(hosts)
    for argv in (["comment", card, "--body=-"], ["--board", "nowhere", "comment", card, "--body-file", "-"]):
        assert [_piped(argv, env, b"keep me\n") for env in (here, away)] == [b"keep me\n"] * 2, argv
    assert _piped(["comment", card, "--body-file", "-"], away, b"taken") == b""


def test_a_forwarded_stdin_is_stored_as_the_same_text(hosts):
    here, away, card = _away(hosts)
    for env in (here, away):
        _piped(["comment", card, "--body-file", "-"], env, "one\r\ntwo\rthree \u00e9".encode())
    with kbc.connect_closing() as conn:
        assert [c.body for c in kb.list_comments(conn, card)] == ["one\r\ntwo\rthree \u00e9"] * 2


def test_a_stdin_cut_off_on_the_way_is_not_a_shorter_text(hosts):
    env, _, card = _away(hosts)
    call = {"argv": ["comment", card, "--body-file", "-"], "env": {}, "files": [], "ask": "ASKED"}
    for sent, said in (('{"b64": "aGFsZg==', "ended before its stdin did"), ('{"error": ["no"]}\n', "--body-file: no")):
        done = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "coordinator", "serve-piped"], env=env,
                              input=json.dumps(call) + "\n" + sent, capture_output=True, text=True, encoding="utf-8",
                              timeout=120, check=False)
        assert done.returncode == 2 and "ASKED\n" in done.stderr and said in done.stderr, done.stderr
    with kbc.connect_closing() as conn:
        assert kb.list_comments(conn, card) == []


def test_the_gate_file_is_the_one_of_the_computer_it_is_typed_on(hosts, tmp_path):
    here, away, card = _away(hosts)
    sides = [(here, tmp_path / "b"), (away, tmp_path / "a")]        # what `gate.json` and `~/gate.json` name on each side
    for env, folder in sides:
        for name in ("gate.json", "@gate.json", "~no-such-user"):
            (folder / name).write_text(json.dumps({"band": f"band-of-{folder.name}"}))
        env["HOME"] = str(folder)

    def ask(env: dict, folder: Path, *argv: str) -> tuple:
        done = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default", "allocation", *argv],
                              env=env, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                              timeout=120, check=False)
        return done.returncode, done.stdout, done.stderr

    for named in ("gate.json", "~/gate.json", "@gate.json", "~no-such-user"):
        for env, folder in sides:
            code, out, err = ask(env, folder, "--fleet", f"--gate={named}")
            assert code == 0 and f"gate band=band-of-{folder.name} " in out, (named, folder, out, err)
    # not there where it is typed, though the board's home has a file of that path
    (tmp_path / "b" / "only-on-b.json").write_text('{"band": "band-of-b"}')
    code, out, err = ask(away, tmp_path / "a", "--fleet", "--gate", "only-on-b.json")
    assert code == 0 and "gate band=? " in out, (out, err)
    os.mkfifo(tmp_path / "pipe")            # one card's block does not read the gate: nothing opens it
    assert ask(away, tmp_path / "a", card, "--gate", str(tmp_path / "pipe")) == ask(here, tmp_path / "b", card)


def test_a_body_file_is_the_same_file_with_the_board_away(hosts, tmp_path):
    here, away, card = _away(hosts)
    home, cwd = tmp_path / "typist", tmp_path / "work"
    (cwd / "~").mkdir(parents=True)
    home.mkdir()
    (cwd / "~" / "body.md").write_text("")
    for env, text in ((here, "typed here"), (away, "typed away")):
        (home / "body.md").write_text(text)
        done = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default", "edit", card,
                               "--body-file", "./~/body.md"], env={**env, "HOME": str(home)}, cwd=cwd,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=120,
                              check=False)
        assert done.returncode == 0, done.stderr
        with kbc.connect_closing() as conn:
            assert kb.get_task(conn, card).body == text


def _typed(argv: list, env: dict, *, script: Path | None = None) -> tuple[int, str, str]:
    """The answer to a command an agent types into its terminal tool, or to one in a script it runs there."""
    command = shlex.join([sys.executable, "-m", "hermes_cli.main", *argv])
    if script is not None:
        script.write_text(f"{command}\n")
        command = f"/bin/sh {shlex.quote(str(script))}"
    wrapper = 'export HERMES_AGENT="${HERMES_AGENT:-true}"\neval ' + "'" + command.replace("'", "'\\''") + "'\nexit $?"
    done = subprocess.run(["bash", "-c", wrapper], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", timeout=120, check=False)
    return done.returncode, done.stdout, done.stderr


@pytest.mark.parametrize("verb", kvi.INLINE_PROSE_VERBS)
def test_text_with_shell_characters_is_refused_alike(hosts, tmp_path, verb):
    here, away, card = _away(hosts)
    base, options = CALLS[verb]
    call = ["kanban", *(card if word == "CARD" else word for word in base), *options["--body-file"][0], "--body", "a -> b"]
    typed = [_typed(call, env) for env in (here, away)]
    assert "prose with shell shapes: use --body-file" in "".join(typed[0][1:]), typed[0]
    assert typed[1] == typed[0]
    in_script = [_typed(call, env, script=tmp_path / "script.sh") for env in (here, away)]
    assert "prose with shell shapes" not in "".join(in_script[0][1:]), in_script[0]
    assert in_script[1] == in_script[0]


def test_a_slash_sends_whether_an_agent_typed_it(hosts, monkeypatch):
    _, away, card = _away(hosts)
    hosts("a")
    for typed in (True, False):
        monkeypatch.setattr(kvi, "_typed_in_agent_shell", lambda answer=typed: answer)
        assert ("prose with shell shapes" in kco.run_slash(f"comment {card} --body 'a -> b'")) is typed


def test_a_caller_of_the_version_before_keeps_its_piped_text(hosts):
    """It read its stdin itself and sent it with the request to ``serve``; hosts are not updated at one moment."""
    env, _, card = _away(hosts)

    def old_caller(*argv: str, text: str) -> subprocess.CompletedProcess:
        call = {"argv": list(argv), "env": {}, "hand": False, "external_server": False, "files": [],
                "stdin": base64.b64encode(text.encode()).decode()}
        return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "coordinator", "serve"], env=env,
                              input=json.dumps(call) + "\n", capture_output=True, text=True, encoding="utf-8", timeout=120,
                              check=False)

    edited = old_caller("edit", card, "--body-file", "-", text="the new text")
    assert edited.returncode == 0, edited.stderr
    created = old_caller("--board", "default", "create", "made", "--assignee", "alpha", "--body-file", "-", "--json",
                         text="its text")
    assert created.returncode == 0, created.stderr
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, card).body == "the new text"
        assert "its text" in (kb.get_task(conn, json.loads(created.stdout)["id"]).body or "")


@pytest.mark.parametrize("taken", ["nothing", "the request"])
def test_a_home_that_stops_taking_the_call_ends_it_at_the_time_limit(hosts, tmp_path, monkeypatch, capfd, taken):
    """More than a pipe holds: the write waits until the other side reads."""
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-c", (
        "import json, sys, time\n"
        "if sys.argv[1] == 'the request': print(json.loads(sys.stdin.buffer.raw.readline())['ask'], file=sys.stderr, flush=True)\n"
        "time.sleep(60)"), taken]) + "\n")
    monkeypatch.setattr(kco, "CALL_S", 3)
    monkeypatch.setattr(kco, "_own_stdin", lambda: {"b64": "x" * 1_000_000})
    argv = ["x" * 1_000_000] if taken == "nothing" else ["comment"]
    pointer = kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd="hermes", epoch=1)
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(kco._send_piped, pointer, {"argv": argv}).result(30) != 0
    assert "b did not answer within 3 s" in capfd.readouterr().err


def test_a_stderr_nobody_reads_does_not_hold_up_the_time_limit(hosts, tmp_path, monkeypatch):
    ssh, ended = tmp_path / "bin" / "ssh", threading.Event()
    ssh.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-c", "import time; time.sleep(60)"]) + "\n")
    monkeypatch.setattr(kco, "CALL_S", 1)
    popen, started = subprocess.Popen, SimpleQueue()

    def start(*args, **kw) -> subprocess.Popen:
        proc = popen(*args, **kw)
        started.put(proc)
        return proc

    monkeypatch.setattr(kco.subprocess, "Popen", start)

    class Full:
        """A pipe that is full: a write waits until someone reads."""
        def write(self, _text: str) -> int:
            ended.wait(30)
            return 0

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stderr", Full())
    pointer = kco.Pointer(state=kco.AWAY, home="b", ssh="b", remote_cmd="hermes", epoch=1)
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(kco._send_piped, pointer, {"argv": ["comment"]})
        try:
            assert started.get(timeout=15).wait(15) != 0
        finally:
            ended.set()
        assert call.result(30) != 0
