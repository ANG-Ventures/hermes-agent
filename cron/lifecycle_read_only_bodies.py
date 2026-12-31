"""Python heredoc bodies that only read files, for the gateway lifecycle guard's referenced-script walk (t_b61420c5).

A file such a body opens is data: the body runs nothing, writes nothing, and its output reaches only the terminal or a
text filter, so a launchctl line in that file never runs. Everything here fails toward the scan."""

import ast
import re
from typing import Iterator, Optional

from approval.detection.bounded_scan import parse_python
from approval.detection.shell_heredoc import _PIPE_FILTER_RE, _find_heredoc_close, _scan_heredoc_command_unit
from cron.lifecycle_guard import (
    _LEX_COMPOUND_CLOSERS,
    _LEX_COMPOUND_OPENERS,
    _LEX_LEAD_WORDS,
    _dotted_name,
    _executed_command_index,
    _lex_shell,
    _python_body_is_mask_safe,
    _python_written_paths,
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


def _terminal_python_bodies(command: str) -> Iterator[tuple[int, int, str]]:
    """Span and text (as python gets it) of each quoted heredoc body that is the program of a plain ``python3`` command
    whose output reaches only the terminal, /dev/null or text filters. None when the command has a group, a compound or
    a word that can move later output (``exec``)."""
    openers: list[tuple[int, int]] = []
    tokens = _lex_shell(command, openers)
    if any(token in {("op", "("), ("op", ")")} for token in tokens):
        return
    start = 0
    while start < len(tokens):
        words, _harmless, end = _simple_command(tokens, start)
        if words and _moves_output(words):
            return
        start = end + 1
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
    start = opener
    while start and tokens[start - 1][0] != "op":
        start -= 1
    words, harmless, end = _simple_command(tokens, start)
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
            target = tokens[i][1] if i < len(tokens) else ""
            operator = value.lstrip("0123456789")
            harmless &= operator in {"<<", "<<-"} or (
                target in {"1", "2"} if operator == ">&" else target == "/dev/null")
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
            # `s.replace(old, new)` is text; with one argument it is `Path.replace`, which moves a file.
            moves = node.func.attr == "replace" and len(node.args) < 2
            node.func.attr = "rename" if moves else _DATA_METHODS.get(node.func.attr, node.func.attr)
        self.generic_visit(node)
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.Subscript:
        if isinstance(node.ctx, ast.Store):  # `counts[k] = v` changes data only: no callable is a value here
            node.ctx = ast.Load()
        self.generic_visit(node)
        return node
