"""What a search leaves out because the read rules refuse it, in the words of rg and find.

The engine must not read such a file at all: dropping its rows afterwards costs time per match, and a full
output buffer or an early stop would show that there were some. It must leave out nothing else: a folder that
has the name of a refused file (a ``.env`` virtualenv) is searched. What no path can state is left to the check
on every row (``_read_allowed``): device and process files, and files reached through a link (a
``--follow`` in the user's ripgrep config).
"""

import collections
import functools
import math
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, Optional

from agent.file_safety import (
    _BLOCKED_PROJECT_ENV_BASENAMES, ReadRules, _resolve_target, deny_key, get_read_block_error, read_rules,
    read_rules_for_pass)

if TYPE_CHECKING:
    from tools.builtin.files.models import ExecuteResult
    from tools.builtin.files.operations import Shell
    from tools.builtin.files.search import Searcher

_SEARCH_SECONDS = 60
_CHECK_SECONDS = 1  # what a long engine run leaves, to end it and to check the rows it had
_LONG_COMMAND = 30_000  # characters; past this a command is sent as stdin
_FOLDS_CASE = sys.platform in ("darwin", "win32")  # as ``deny_key`` compares


class SearchCall:
    """One search: the paths it must not return (``refused``; None: the caller has no read rules), where the
    refused places are, and the ``deadline`` for all of it, hints included."""

    def __init__(self, refused: Optional[Callable[[str], bool]] = None) -> None:
        self.refused = refused
        self.deadline = time.monotonic() + _SEARCH_SECONDS
        self._below: dict[str, Optional[list[str]]] = {}
        self.new_rows()

    def new_rows(self) -> None:
        """An engine has just answered: its rows are judged by where the refused places are now, looked up once
        for all of them, and never by an older look."""
        self._rules: list[Optional[ReadRules]] = []
        self._verdicts: dict[str, bool] = {}

    @property
    def rules(self) -> Optional[ReadRules]:
        """The refused places for these rows; None (check every path on its own) when they cannot be listed. No
        folder's real path is kept from one use to the next: a folder can become a link to a refused one."""
        if not self._rules:
            self._rules.append(read_rules_for_pass())
        rules = self._rules[0]
        return rules and rules._replace(parents={})

    def refuses(self, path: str) -> bool:
        if self.refused is None:
            return False
        if path not in self._verdicts:  # a reply has many rows for one file
            self._verdicts[path] = self.refused(path)
        return self._verdicts[path]

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def too_late(self) -> bool:
        """Whether an engine started now could not be killed, and its rows checked, in time."""
        return time.monotonic() + _CHECK_SECONDS >= self.deadline

    def seconds(self, limit: float) -> int:
        """How long a command may take that would get ``limit`` on its own."""
        return max(1, math.ceil(min(limit, self.deadline - time.monotonic())))

    def below(self, shell: "Shell", root: str) -> Optional[list[str]]:
        """``refused_below``, asked once per root."""
        if root not in self._below:
            self._below[root] = refused_below(shell, root, self.rules or read_rules())
        return self._below[root]


def engine_seconds(deadline: float, limit: float) -> float:
    """How long an engine run may take when it and its read checks must end by ``deadline``, ``limit`` in all."""
    left = deadline - time.monotonic()
    return max(1, left - _CHECK_SECONDS if limit > 10 else math.ceil(left))


def run_command(shell: "Shell", command: str, timeout: float, cwd: Optional[str] = None) -> "ExecuteResult":
    """``shell.run`` for a command that names refused places, however many: Linux takes 128 KiB in one argument,
    and the command is one of bash (quoted again, and so longer, over ssh). A backend takes whole seconds."""
    timeout = math.ceil(timeout)
    if len(command) <= _LONG_COMMAND:
        return shell.run(command, cwd=cwd, timeout=timeout)
    return shell.run('eval "$(cat)"', cwd=cwd, timeout=timeout, stdin_data=command)


# --- rows ---------------------------------------------------------------------------------------


class _Rows(NamedTuple):
    """One engine run: its stdout, its stderr, and how it ended."""
    text: str
    diagnostics: str
    exit_code: int
    limit_reason: Optional[str] = None
    error: Optional[str] = None  # the reply cannot be read as rows at all


def _allowed_before(deadline: float, records: list[tuple[str, str]], call: SearchCall,
                    refused: Callable[[str], bool]) -> tuple[list[tuple[str, str]], bool]:
    """``(the records an engine just printed that the read rules allow, whether all of them were checked before
    deadline)``."""
    call.new_rows()
    allowed = []
    for record in records:
        if time.monotonic() >= deadline:
            return allowed, False
        if not refused(record[0]):
            allowed.append(record)
    return allowed, True


def _read_allowed(run: Callable[[int, float], _Rows], split: Callable[[str], tuple[list[tuple[str, str]], int]],
                  limit: int, call: SearchCall) -> tuple[_Rows, list[tuple[str, str]], int]:
    """``(last run, its first ``limit`` records the read rules allow, records left out as unreadable)``.
    ``run(fetch, timeout)`` runs the engine for its first ``fetch`` records. Refused ones (few: the engine
    skips what ``refused_below`` lists) are dropped before anything is counted or cut, and a longer
    list is read when they took places in it: whether a refused file matches must not show in a total, a page
    or a "truncated". The engine runs and the read checks together end by the call's deadline."""
    if call.too_late():
        return _Rows("", "", 124, "search_timeout"), [], 0
    fetch = limit
    while True:
        rows = run(fetch, engine_seconds(call.deadline, _SEARCH_SECONDS))
        records, unreadable = split(rows.text)
        allowed, checked = _allowed_before(call.deadline, records, call, call.refuses)
        if rows.error or rows.limit_reason or (checked and (
                len(allowed) + unreadable >= limit or len(records) + unreadable < fetch)):
            return rows, allowed[:limit], unreadable
        if not checked or call.expired():
            return rows._replace(exit_code=124, limit_reason="search_timeout"), allowed[:limit], unreadable
        fetch *= 4


# --- places -------------------------------------------------------------------------------------


def _kinds(shell: "Shell", paths: list[str]) -> list[str]:
    """``d`` for a folder, ``f`` for anything else that exists, ``-`` for nothing. A path the backend gives no
    answer for counts as ``f``: it is left out of the search."""
    if shell.host_fs:
        return ["d" if os.path.isdir(path) else "f" if os.path.lexists(path) else "-" for path in paths]
    if not paths:
        return []
    asked = "\n".join(path if "\n" not in path else "" for path in paths)  # an empty line gets no answer
    reply = shell.run(
        "__n=0; while IFS= read -r __p || [ -n \"$__p\" ]; do if [ -z \"$__p\" ]; then :; "
        "elif [ -d \"$__p\" ]; then echo \"place $__n d\"; "
        "elif [ -e \"$__p\" ] || [ -L \"$__p\" ]; then echo \"place $__n f\"; else echo \"place $__n -\"; fi; "
        "__n=$((__n + 1)); done", cwd=shell.lookup_cwd(), timeout=10, stdin_data=asked)
    answers = dict(re.findall(r"^place (\d+) ([df-])\r?$", reply.stdout or "", re.MULTILINE))
    return [answers.get(str(n), "f") for n in range(len(paths))]


def refused_below(shell: "Shell", root: str, rules: ReadRules) -> Optional[list[str]]:
    """The refused files and folders below ``root``, relative to it; None when ``root`` itself is refused."""
    native = shell.native_path(root)
    target = _resolve_target(native)
    if target is None:
        return []
    if get_read_block_error(native, rules) and (rules.in_tree(str(target)) or _kinds(shell, [native]) != ["d"]):
        return None
    top = [deny_key(part) for part in target.parts]
    # A folder that has the name of a refused file is not refused, nor is what it holds.
    inside = [(place, wanted) for group, wanted in ((rules.file_places, "f"), (rules.tree_places, "df")) for place in group
              if len(place.parts) > len(top) and [deny_key(part) for part in place.parts[:len(top)]] == top]
    kinds = _kinds(shell, [str(place) for place, _ in inside])
    return list(dict.fromkeys(
        "/".join(place.parts[len(top):]) for (place, wanted), kind in zip(inside, kinds) if kind in wanted))


def _below(root: str, relative: str) -> set[str]:
    """The path an engine prints for ``relative`` below the search ``root`` it was given: the root stays as it
    is (``home//`` gives ``home//auth.json``), except in an engine that trims it."""
    return {root + relative if root.endswith("/") else f"{root}/{relative}", f"{root.rstrip('/')}/{relative}"}


def _as_rg_matches(path: str, cwds: Iterable[str]) -> list[str]:
    """The forms in which rg can hold ``path`` against a glob. It takes a leading ``./`` off, more than once,
    and its own directory, as bytes: from ``/x``, ``/xhome/a`` is matched as ``home/a``."""
    forms = [path]
    for form in forms:  # grows while it is read
        shorter = [form[2:]] if form.startswith("./") else []
        for cwd in cwds:
            if form.startswith(cwd):
                shorter += [form[len(cwd):], form[len(cwd):].removeprefix("/")]
        forms += [text for text in dict.fromkeys(shorter) if text and text not in forms]
    return forms


def _rg_literal(text: str) -> str:
    """A glob for ``text`` itself. rg matches a class byte by byte, so only ASCII can stand in one; braces keep
    a wide space at the end, which rg would trim."""
    return re.sub(r"[\[\]*?{}\\\s]", lambda c: f"[{c[0]}]" if c[0].isascii() else f"{{{c[0]}}}", text)


def _rg_either(texts: Iterable[str]) -> list[str]:
    """Globs that match one of ``texts`` each and together all of them. Older rg reads no braces in braces."""
    globs = [_rg_literal(text) for text in texts]
    plain = [glob.replace(",", "[,]") for glob in globs if glob and "{" not in glob]
    alone = [glob for glob in globs if not glob or "{" in glob]
    return [*([f"{{{','.join(plain)}}}"] if len(plain) > 1 else plain), *alone]


def _rg_together(paths: Iterable[str]) -> list[str]:
    """Globs for ``paths`` and nothing else, few: every profile has the same places, and rg ends with ``error
    building NFA`` on some 2,500 globs that ignore case. Paths that differ in one part are ``a/{b,c}/d``."""
    ways: dict[str, list[tuple[str, str, str]]] = {}
    for path in dict.fromkeys(paths):
        parts = path.split("/")
        ways[path] = [("".join(f"{part}/" for part in parts[:n]), part, "".join(f"/{part}" for part in parts[n + 1:]))
                      for n, part in enumerate(parts) if part]
    shared = collections.Counter((before, after) for found in ways.values() for before, _, after in found)
    names: dict[tuple[str, str], list[str]] = {}
    for found in ways.values():
        before, name, after = max(found, key=lambda way: shared[way[0], way[2]])
        names.setdefault((before, after), []).append(name)
    ends: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for (before, after), found_names in names.items():
        ends.setdefault((before, tuple(sorted(found_names))), []).append(after)
    return [f"{_rg_literal(before)}{name}{after}" for (before, found_names), afters in ends.items()
            for name in _rg_either(found_names) for after in _rg_either(afters)]


# --- names --------------------------------------------------------------------------------------


@functools.cache
def _refused_spellings() -> list[tuple[str, ...]]:
    """The file names the read rules refuse anywhere, in every spelling that folds to one: per position the
    characters it can have, several only for ASCII letters (``ſ`` folds to ``s`` and ``ﬆ`` to ``st``)."""
    odd = [(char, char.casefold()) for char in map(chr, range(0x80, 0x10000)) if char.casefold().isascii()]

    def spell(rest: str) -> list[tuple[str, ...]]:
        if not rest:
            return [()]
        steps = [("".join(sorted({rest[0], rest[0].upper()})), 1)]
        steps += [(char, len(folded)) for char, folded in odd if rest.startswith(folded)]
        return [(chars, *tail) for chars, length in steps for tail in spell(rest[length:])]

    return [spelling for name in sorted(_BLOCKED_PROJECT_ENV_BASENAMES) for spelling in spell(name)]


def _name_glob(positions: Iterable[str]) -> str:
    return "".join(chars if len(chars) == 1 else f"[{chars}]" for chars in positions)


@functools.cache
def refused_name_globs() -> list[str]:
    """``_refused_spellings`` as globs that rg, find and grep read alike, in any locale."""
    return [_name_glob(spelling) for spelling in _refused_spellings()]


_GLOB_TOKEN_RE = re.compile(r"\\(?P<escaped>.)|(?P<cls>\[[!^]?\]?[^\]]*\])|(?P<stars>\*+)|(?P<char>[^\\\[])", re.DOTALL)
_MOST_GLOBS = 300  # past this many, a file_glob is answered with ``refused_name_globs`` as they are


def _stars(token: str, before: str, after: str, in_braces: bool) -> list[str]:
    """A run of stars as tokens: ``**`` crosses folders only as a whole part of the path."""
    starts = not before or (in_braces and before[-1] in "{,")
    ends = not after or (in_braces and not starts and after[0] in ",}")
    if token != "**" or not (starts or before[-1] == "/") or not (ends or after[0] == "/"):
        return ["*"]
    return ["**", "/", "*"] if ends else ["**"]


def _without_braces(glob: str) -> Optional[list[list[str]]]:
    """Every sequence of tokens ``glob`` stands for (``{a,b}*`` is ``a*`` and ``b*``); None when rg refuses it
    or there are too many. An empty alternative counts for nothing, as in rg."""
    outer: list[tuple[list[list[str]], list[list[str]]]] = []
    done: list[list[str]] = []
    now: list[list[str]] = [[]]
    at = 0
    while at < len(glob):
        match = _GLOB_TOKEN_RE.match(glob, at)
        if match is None or len(now) + len(done) > _MOST_GLOBS:
            return None
        at, token = match.end(), match[0]
        if token == "{":
            outer.append((done, now))
            done, now = [], [[]]
        elif token == "," and outer:
            done, now = done + now, [[]]
        elif token == "}":
            if not outer:
                return None
            options = [option for option in done + now if option] or [[]]
            done, before = outer.pop()
            now = [[*start, *option] for start in before for option in options]
        else:
            options = [["/"] if token == "\\/" else [token]]
            if match["stars"]:
                options = [_stars(token, glob[:match.start()], glob[at:], bool(outer))]
            elif match["cls"] and ord("/") in (_token_bytes(token)[0] or ()):
                options.append(["/"])  # rg lets a class such as ``[!a]`` cross into a folder
            now = [[*start, *option] for start in now for option in options]
    return None if outer else now


def _token_bytes(token: str) -> list[Optional[set[int]]]:
    """The bytes a token can match, per byte of the name (None: any), as rg's byte-wise globs have it."""
    if token == "?":
        return [None]
    if token[0] != "[" or len(token) == 1:
        return [{byte} for byte in token[-1].encode("utf-8", "surrogateescape")]
    inner = token[1:-1]
    negated = inner[:1] in ("!", "^")
    members: set[int] = set()
    for low, dash, high in re.findall(r"(.)(?:(-)(.))?", inner[negated:], re.DOTALL):
        first, last = low.encode("utf-8", "surrogateescape"), (high or low).encode("utf-8", "surrogateescape")
        members.update((*first, *last), range(first[-1], last[0] + 1) if dash else ())
    return [set(range(256)) - members if negated else members]


def _names_in_both(tokens: list[str], spelling: tuple[str, ...]) -> set[tuple[str, ...]]:
    """What the glob ``tokens`` and ``spelling`` both match, as spellings (of bytes, written as Latin-1)."""
    wanted: list[str | set[int] | None] = []
    for token in tokens:
        wanted += ["*"] if token[0] == "*" else _token_bytes(token)
    name = [part for chars in spelling
            for part in ([chars] if len(chars) > 1 else chars.encode("utf-8").decode("latin-1"))]

    @functools.cache
    def meet(at: int, pos: int) -> frozenset[tuple[str, ...]]:
        if at == len(wanted):
            return frozenset([()] if pos == len(name) else [])
        want = wanted[at]
        if isinstance(want, str):  # a star
            longer = meet(at, pos + 1) if pos < len(name) else ()
            return meet(at + 1, pos) | {(name[pos], *tail) for tail in longer}
        common = "".join(c for c in name[pos] if want is None or ord(c) in want) if pos < len(name) else ""
        return frozenset((common, *tail) for tail in meet(at + 1, pos + 1)) if common else frozenset()

    return set(meet(0, 0))


def _files_in(shell: "Shell", folder: str, spellings: list[tuple[str, ...]]) -> list[bool]:
    """Whether ``folder`` holds a file each of ``spellings`` matches; True where that cannot be told."""
    if not spellings:
        return []
    if shell.host_fs:
        try:
            names = os.listdir(folder)
        except OSError:
            return [True] * len(spellings)
        return [any(re.fullmatch("".join(f"[{re.escape(chars)}]" for chars in spelling), name)
                    and not os.path.isdir(os.path.join(folder, name)) for name in names) for spelling in spellings]
    asked = "; ".join(
        f"__k=-; for __f in {_name_glob(spelling)}; do if [ -d \"$__f\" ]; then :; "
        f"elif [ -e \"$__f\" ] || [ -L \"$__f\" ]; then __k=f; fi; done; echo \"place {n} $__k\""
        for n, spelling in enumerate(spellings))
    reply = shell.run(f"cd {shell.quote(folder)} && {{ {asked}; }}", cwd=shell.lookup_cwd(), timeout=10)
    none = set(re.findall(r"^place (\d+) -\r?$", reply.stdout or "", re.MULTILINE))
    return [str(n) not in none for n in range(len(spellings))]


def _cut_spellings(shell: "Shell", cwds: Iterable[str]) -> list[tuple[str, ...]]:
    """What rg holds of the refused names that go on from its own directory's (``_as_rg_matches``): from
    ``/p/.env``, ``/p/.env.production`` is ``.production``. So is ``/p/.env/.production``: while there is such a
    file, in any case, the name is not listed, and the refused one is left to the check on every row."""
    found: dict[tuple[str, ...], bool] = {}
    for cwd in cwds:
        cut = []
        start = os.path.basename(cwd.rstrip("/"))
        for spelling in _refused_spellings():
            if start and len(start) < len(spelling) and all(char in chars for char, chars in zip(start, spelling)):
                cut.append(spelling[len(start):])
        for rest, there in zip(cut, _files_in(shell, cwd, cut)):
            found[rest] = found.get(rest, False) or there
    return [rest for rest, there in found.items() if not there]


def _refused_in_glob(file_glob: str, cut: Iterable[tuple[str, ...]] = ()) -> list[str]:
    """rg globs that take back the refused names ``file_glob`` selects, and nothing else: a ``file_glob``
    outranks a file type. ``cut``: see ``_cut_spellings``. The last one lets the folders ``file_glob`` had
    selected in again, since no glob can mean files only."""
    # rg reads a glob as a line of a .gitignore, without the spaces at its end.
    line = file_glob if file_glob.endswith("\\ ") else file_glob.rstrip()
    if not line or line[0] in "!#" or line[-1] == "/":
        return []
    anchored = "/" in line
    texts = _without_braces(line.removeprefix("/"))
    globs: dict[str, None] = {}
    for tokens in texts or ():
        split = len(tokens) - tokens[::-1].index("/") if "/" in tokens else 0
        folder = ("/" if anchored else "/**/" if split else "") + "".join(tokens[:split])
        held = [(folder, spelling) for spelling in _refused_spellings()]
        if tokens[:split] in ([], ["**", "/"]):
            held += [("/", spelling) for spelling in cut]
        for start, spelling in held:
            globs.update((f"!{start}{_name_glob(both).encode('latin-1').decode('utf-8')}", None)
                         for both in sorted(_names_in_both(tokens[split:], spelling)))
    if texts is None or len(globs) > _MOST_GLOBS:
        globs = dict.fromkeys(f"!{name}" for name in (*refused_name_globs(), *(f"/{_name_glob(rest)}" for rest in cut)))
    return [*globs, f"{line}/"] if globs else []


# --- arguments ----------------------------------------------------------------------------------


def rg_refused_args(shell: "Shell", skip: dict[str, list[str]], file_glob: Optional[str],
                    cwd: Optional[str] = None) -> list[str]:
    """rg arguments that leave out every refused name and, for each root in ``skip``, the places
    ``refused_below`` found there. They go behind the caller's ``file_glob``: the last matching glob
    decides. ``cwd`` is where rg runs, when that is not the session directory."""
    # The names are a file type, not a glob: a glob would also skip a readable folder of that name.
    args = [*(f"--type-add {shell.quote(f'refusedenv:{name}')}" for name in refused_name_globs()),
            "--type-not refusedenv"]
    cwd = cwd or shell.lookup_cwd() or shell.cwd
    cwds = [base for base in dict.fromkeys((cwd, os.path.realpath(cwd))) if base]
    taken_back = _refused_in_glob(file_glob, _cut_spellings(shell, cwds)) if file_glob else []
    globs = [("--glob", glob) for glob in taken_back]
    forms = [form for root, places in skip.items() for place in places for path in sorted(_below(root, place))
             for form in _as_rg_matches(path, cwds)]
    # The first ``/`` anchors the glob at the start of the path and is not part of it.
    globs += [("--iglob", f"!/{glob}") for glob in _rg_together(forms)] if _FOLDS_CASE else [
        ("--glob", f"!/{_rg_literal(form)}") for form in forms]
    return [*args, *(word for flag, glob in dict.fromkeys(globs) for word in (flag, shell.quote(glob)))]


def find_operand(root: str) -> str:
    """``root`` as find takes it for a place to search: ``-x``, ``(`` and ``!`` would be parts of its expression."""
    return f"./{root}" if root.startswith("-") or root in ("(", ")", "!", ",") else root


def find_refused_prune(shell: "Shell", skip: dict[str, list[str]]) -> str:
    """find clause that skips every refused name and, for each root in ``skip``, its refused places."""
    i = "i" if _FOLDS_CASE else ""
    by_name: dict[str, list[str]] = {}
    for path in (path for root, places in skip.items() for place in places for path in sorted(_below(root, place))):
        path = re.sub(r"([\[\]*?\\])", r"\\\1", path)
        by_name.setdefault(path.rpartition("/")[2], []).append(f"-{i}path {shell.quote(path)}")
    # By name first: every profile has the same few, and find would try thousands of paths on each file.
    refused_paths = "".join(f"-{i}name {shell.quote(name)} \\( {' -o '.join(paths)} \\) -o " for name, paths in by_name.items())
    names = " -o ".join(f"-name {shell.quote(name)}" for name in refused_name_globs())
    return f"\\( {refused_paths}! -type d \\( {names} \\) \\) -prune"


# --- one file -----------------------------------------------------------------------------------


def _file_facts(found: Any) -> Any:
    """What a read found out about the file, without its name: the bytes of ``_read_exact_bytes``, or the fields
    of a ``ReadResult``."""
    if isinstance(found, tuple):
        return found[0]
    return found.content, found.file_size, found.is_binary, found._too_large  # not_found: a dangling link is there


def read_judged(searcher: "Searcher", path: str, read: Callable[[str], Any]) -> tuple[Any, bool]:
    """``read(path)``, and whether to keep that file's text private: the read rules refuse it. Asked before and
    after the read, and on both spellings a mounted path has. A link can lead elsewhere just while it is read
    (``patch_tool`` has resolved the links there were), so the file it was seen to lead to is judged and read
    too: any other text is private."""
    spellings = {path, searcher.shell.expand_path(path)}
    native = os.path.normpath(searcher.shell.native_path(path))
    real = os.path.realpath(native) if searcher.shell.host_fs else native
    linked = os.path.normcase(real) != os.path.normcase(native)
    if linked:
        spellings.add(real)
    private = any(map(searcher.read_refused, spellings))
    found = read(path)
    if linked and not private and not getattr(found, "is_image", False):  # known by its name alone, not read
        private = _file_facts(found) != _file_facts(read(real))
    return found, private or any(map(searcher.read_refused, spellings))
