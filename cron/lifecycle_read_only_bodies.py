"""Python heredoc bodies that only read files, for the gateway lifecycle guard's referenced-script walk (t_b61420c5).

A file such a body opens is data: the body runs nothing, writes nothing, and its output reaches only the terminal or a
text filter, so a launchctl line in that file never runs. Everything here fails toward the scan."""

import ast
import re
import shlex
from typing import Iterator, Optional

from approval.detection.bounded_scan import parse_python
from approval.detection.shell_heredoc import _PIPE_FILTER_RE, _find_heredoc_close, _scan_heredoc_command_unit
from cron.lifecycle_guard import (
    _LEX_COMPOUND_CLOSERS,
    _LEX_COMPOUND_OPENERS,
    _LEX_LEAD_WORDS,
    _MASK_OPEN_WRITE_MODES,
    _SHELL_EXECUTABLES,
    _commands_execute,
    _dotted_name,
    _element_span,
    _executed_command_index,
    _lex_shell,
    _pipes_into_unknown_program,
    _python_body_is_mask_safe,
    _python_written_paths,
    _shell_functions,
    _writes_then_runs,
)

_Token = tuple[str, str]

# Around these a body's output can go somewhere its own command line does not show (`{ …; } | sh`, `exec > x.sh`).
_REDIRECTING_WORDS = (_LEX_COMPOUND_OPENERS | _LEX_COMPOUND_CLOSERS | _LEX_LEAD_WORDS
                      | {"function", "exec", "coproc", "eval", "source", ".", "trap"})
# By full spelling, not basename: `./python3` can be any program, and what it does with the body is unknown.
_PYTHON_RE = re.compile(
    r"(?:/usr/(?:local/)?bin/|/opt/homebrew/(?:opt/python@[\d.]+/)?bin/)?python(?:3(?:\.\d+)*)?")
_PYTHON_FLAG_RE = re.compile(r"-[BEIOPSqsu]+")  # not -c, -m, -i, -x: the heredoc must be the program

# Calls whose result is plain data, as the call of the same kind that `_python_body_is_mask_safe` already knows.
_DATA_CALLS = {
    **{f"os.path.{name}": "str" for name in (
        "abspath", "basename", "dirname", "exists", "expanduser", "getmtime", "getsize", "isdir", "isfile", "join",
        "realpath")},
    "collections.Counter": "dict",
}
_PROCESS_CALLS = frozenset({
    "os.system", "os.popen", "subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output",
    "subprocess.Popen", "subprocess.getoutput", "subprocess.getstatusoutput",
})
_DATA_METHODS = {"index": "find", "rindex": "find", "rfind": "find", "most_common": "items"}


def without_read_only_python_bodies(command: str) -> str:
    """*command* with every python heredoc body that only reads files blanked, line count kept. For the text of the
    whole call only: a script or ``sh -c`` payload inherits an output its own text does not show."""
    if "<<" not in command:
        return command
    for start, end, body in reversed(list(_terminal_python_bodies(command))):
        if _only_reads(body):
            command = command[:start] + "\n" * command.count("\n", start, end) + command[end:]
    return command


def output_may_run(command: str) -> bool:
    """What a script or python body in *command* prints may be run: it is written to a file and something runs later, it
    is piped into a program that may run it, or it stands where a command name does (``$(bash report.sh)``)."""
    tokens = _lex_shell(command)
    if any(words[0].startswith(("$(", "`")) for words in _simple_commands(tokens)):
        return True
    functions = _shell_functions(tokens)
    carries = piped = moved = False
    start = 0
    while start < len(tokens):
        commands, end = _element_span(tokens, start)
        if commands:
            carries = carries and piped
            if carries and _commands_execute(commands, functions):
                return True
            carries = carries or any(_runs_a_script(words, functions) for words in commands)
            moved |= carries and (_redirects(tokens[start:end]) or any("tee" in words for words in commands))
            piped = False
        piped |= tokens[end:end + 1] in ([("op", "|")], [("op", "|&")])
        start = end + 1
    return moved and _writes_then_runs(command) or _pipes_into_unknown_program(command)


def _runs_a_script(words: list[str], functions: dict[str, list[list[str]]]) -> bool:
    """*words* can run a script the guard reads, or (``exec``) moves the output of one."""
    index = _executed_command_index(words)
    name = "" if index is None else words[index]
    base = name.rpartition("/")[2]
    return "/" in name or name in functions or "exec" in words or bool(
        base in _SHELL_EXECUTABLES | {"source", ".", "eval"} or base.endswith((".sh", ".bash", ".zsh"))
        or _PYTHON_RE.fullmatch(base))


def _redirects(tokens: list[_Token]) -> bool:
    return any(kind == "redir" and not _is_harmless_redirect(value, tokens[i + 1:i + 2])
               for i, (kind, value) in enumerate(tokens))


def _is_harmless_redirect(operator: str, target: list[_Token]) -> bool:
    """A heredoc, ``2>&1`` or /dev/null."""
    word, operator = target[0][1] if target else "", operator.lstrip("0123456789")
    return operator in {"<<", "<<-"} or (word in {"1", "2"} if operator == ">&" else word == "/dev/null")


def without_paths_only_read(command: str, bodies: tuple[str, ...], output_runs: bool) -> list[str]:
    """*bodies*, the python heredoc bodies of *command*, without the paths they only read. Unchanged when what they
    print may run, or when one goes to a program that is python by name only (``./python3``)."""
    if output_runs or any(not _PYTHON_RE.fullmatch(program) for program, _offset in _python_heredocs(command)):
        return list(bodies)
    return [mask_read_only_python_paths(body) for body in bodies]


def mask_read_only_python_paths(body: str) -> str:
    """Exclude literal paths read as diagnostic data, never executable input.

    Unknown Python expressions retain the conservative referenced-script scan.
    A path handed to os.system/subprocess remains visible to that scan.
    """
    if not body.isascii():  # AST columns are UTF-8 byte offsets; fail closed.
        return body
    try:
        tree = parse_python(body)
    except SyntaxError:
        return body
    # Whole-body allowlist, not a deny-list of rebinding shapes: see
    # _python_body_is_mask_safe for why in-place mutation defeats deny-lists.
    if not _python_body_is_mask_safe(tree):
        return body
    lines = body.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    # Inside a mask-safe body every value is built-in data (see the allowlist
    # note above): no callable can be reached or rebound, `subprocess.run` only
    # takes a constant argv, and callback keywords are constants. So a file
    # opened by a literal path can only ever be READ -- sliced, searched,
    # printed -- never executed. Mask EVERY literal `open(...)` / `Path(...)`
    # operand, not only the `reversed(open(..).read().splitlines())` loop and
    # `print(Path(..).read_text())` shapes the first version recognised: on
    # 2026-10-12 `spec = open(p).read(); print(spec[i:j])` (printing a slice
    # of a vault spec that names a gateway unit) was blocked because its path
    # kept the referenced-script scan, which then judged the DOCUMENT as a
    # script (card t_4fded0bd).
    spans = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in {"open", "Path"} and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.end_lineno is not None and node.end_col_offset is not None):
            continue
        if (node.func.id == "open" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in _MASK_OPEN_WRITE_MODES):
            continue  # a WRITTEN path stays a mention candidate for the shell walk
        spans.append((offsets[node.lineno - 1] + node.col_offset,
                      offsets[node.end_lineno - 1] + node.end_col_offset))
    for start, end in sorted(spans, reverse=True):
        body = body[:start] + "read_only_path" + body[end:]
    return body


def python_process_commands(command: str) -> Iterator[str]:
    """Shell text of each process a python heredoc body in *command* starts: a constant string, or a list in which an
    element that is not a constant reads as ``arg``."""
    for _program, offset in _python_heredocs(command):
        end, specs, _unknown, _operators, _owner = _scan_heredoc_command_unit(command, offset)
        close = _find_heredoc_close(command, end + 1, specs[0][0], specs[0][1]) if len(specs) == 1 else None
        if close is None:
            continue
        body = command[end + 1:max(end + 1, command.rfind("\n", 0, close - 1) + 1)]
        try:
            tree = parse_python(re.sub(r"(?m)^\t+", "", body) if specs[0][1] else body)
        except (SyntaxError, ValueError):
            continue
        yield from _process_commands(tree)


def _process_commands(tree: ast.AST) -> Iterator[str]:
    spelled: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            prefix = f"{node.module}." if isinstance(node, ast.ImportFrom) else ""
            spelled.update({alias.asname or alias.name: prefix + alias.name for alias in node.names})
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first, dot, rest = (_dotted_name(node.func) or "").partition(".")
        if spelled.get(first, first) + dot + rest not in _PROCESS_CALLS:
            continue
        argv = node.args[0]
        if isinstance(argv, ast.Constant) and isinstance(argv.value, str):
            yield argv.value
        elif isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
            words = [str(item.value) if isinstance(item, ast.Constant) else "arg" for item in argv.elts]
            # With shell=True the first element is the shell text and the rest are its $0, $1, ...
            in_shell = any(kw.arg == "shell" and getattr(kw.value, "value", True) for kw in node.keywords)
            yield words[0] if in_shell else shlex.join(words)


def _python_heredocs(command: str) -> Iterator[tuple[str, int]]:
    """The program, as spelled, and the ``<<`` offset of each heredoc a command named ``python`` reads."""
    openers: list[tuple[int, int]] = []
    tokens = _lex_shell(command, openers) if "<<" in command else []
    for offset, index in openers:
        words = _simple_command(tokens, _command_start(tokens, index))[0]
        run = _executed_command_index(words) if words else None
        if run is not None and _PYTHON_RE.fullmatch(words[run].rpartition("/")[2]):
            yield words[run], offset


def _simple_commands(tokens: list[_Token]) -> Iterator[list[str]]:
    start = 0
    while start < len(tokens):
        words, _harmless, end = _simple_command(tokens, start)
        if words:
            yield words
        start = end + 1


def _command_start(tokens: list[_Token], index: int) -> int:
    while index and tokens[index - 1][0] != "op":
        index -= 1
    return index


def _terminal_python_bodies(command: str) -> Iterator[tuple[int, int, str]]:
    """Span and text (as python gets it) of each quoted heredoc body that is the program of a plain ``python3`` command
    whose output reaches only the terminal, /dev/null or text filters. None when the command has a group, a compound or
    a word that can move later output (``exec``)."""
    openers: list[tuple[int, int]] = []
    tokens = _lex_shell(command, openers)
    if any(token in {("op", "("), ("op", ")")} for token in tokens):
        return
    if any(_moves_output(words) for words in _simple_commands(tokens)):
        return
    previous_end = -1
    for offset, index in openers:
        end, specs, unknown, _operators, _owner = _scan_heredoc_command_unit(command, offset)
        shares_line = end == previous_end
        previous_end = end
        if unknown or shares_line or len(specs) != 1 or not _runs_python_to_terminal(tokens, index):
            continue
        delimiter, strip_tabs, quoted, _opener = specs[0]
        close = _find_heredoc_close(command, end + 1, delimiter, strip_tabs) if quoted else None
        if close is not None:
            start, stop = end + 1, max(end + 1, command.rfind("\n", 0, close - 1) + 1)
            body = command[start:stop]
            yield start, stop, re.sub(r"(?m)^\t+", "", body) if strip_tabs else body


def _moves_output(words: list[str]) -> bool:
    """These words can send the output of later commands elsewhere, or cannot be read (``$E > x.sh``)."""
    index = _executed_command_index(words)
    run = "" if index is None else words[index]
    return "exec" in words or bool({words[0], run} & _REDIRECTING_WORDS) or run.startswith(("$", "`"))


def _runs_python_to_terminal(tokens: list[_Token], opener: int) -> bool:
    words, harmless, end = _simple_command(tokens, _command_start(tokens, opener))
    index = _executed_command_index(words) if words else None
    if not harmless or index is None or not _PYTHON_RE.fullmatch(words[index]):
        return False
    options = words[index + 1:]
    while options and _PYTHON_FLAG_RE.fullmatch(options[0]):
        options = options[1:]
    if options and options[0] != "-":
        return False  # a script file or -c is the program, and this heredoc is its input
    while end < len(tokens) and tokens[end][1] in {"|", "|&"}:
        words, harmless, end = _simple_command(tokens, end + 1)
        if not harmless or not words or not _PIPE_FILTER_RE.search(words[0]):
            return False
    return True


def _simple_command(tokens: list[_Token], start: int) -> tuple[list[str], bool, int]:
    """Words of the simple command at *start*, whether it redirects nothing but a heredoc, ``2>&1`` or /dev/null, and
    the index of the operator that ends it."""
    words: list[str] = []
    harmless, i = True, start
    while i < len(tokens) and tokens[i][0] != "op":
        kind, value = tokens[i]
        if kind == "redir":
            i += 1
            harmless &= _is_harmless_redirect(value, tokens[i:i + 1])
        else:
            words.append(value)
        i += 1
    return words, harmless, i


def _only_reads(body: str) -> bool:
    """*body* runs nothing and writes nothing: every node is on the guard's allowlist once the data calls above are
    spelled as ones it knows, no process is started and no file is opened for writing."""
    try:
        tree = parse_python(body)
    except (SyntaxError, ValueError):
        return False
    if _python_written_paths(body) != set():
        return False
    try:
        tree = _KnownSpellings().visit(tree)
    except RecursionError:  # a long `a + b + ...`: valid python, so the scan reads the body instead
        return False
    return _python_body_is_mask_safe(tree)


class _KnownSpellings(ast.NodeTransformer):
    """Rewrites the extra data forms for ``_python_body_is_mask_safe``. It drops ``import os`` / ``collections`` but
    not their names, so any other use of the module is left as a name the allowlist refuses."""

    def visit_Import(self, node: ast.Import) -> Optional[ast.Import]:
        # `subprocess` stays, renamed to a module the allowlist refuses: this body may start no process.
        names = [ast.alias("os" if alias.name == "subprocess" else alias.name, alias.asname)
                 for alias in node.names if alias.asname or alias.name not in {"os", "collections"}]
        return ast.Import(names) if names else None

    def visit_Call(self, node: ast.Call) -> ast.Call:
        known = _DATA_CALLS.get(_dotted_name(node.func) or "")
        if known:
            node.func = ast.Name(known, ast.Load())
        elif isinstance(node.func, ast.Attribute):
            node.func.attr = _DATA_METHODS.get(node.func.attr, node.func.attr)
        self.generic_visit(node)
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.Subscript:
        if isinstance(node.ctx, ast.Store):  # `counts[k] = v` changes data only: no callable is a value here
            node.ctx = ast.Load()
        self.generic_visit(node)
        return node
