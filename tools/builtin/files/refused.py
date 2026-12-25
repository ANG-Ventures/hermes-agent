"""What a search leaves out because the read rules refuse it, in the words of rg and find.

The engine must not read such a file at all: dropping its rows afterwards costs time per match, and a full
output buffer or an early stop would show that there were some. It must leave out nothing else: a folder that
has the name of a refused file (a ``.env`` virtualenv) is searched. What no path can state is left to the check
on every row (``_read_allowed``): device and process files, and what ``refused_behind_links`` did not get to.
"""

import collections
import functools
import itertools
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, Optional

from agent.file_safety import (
    _BLOCKED_PROJECT_ENV_BASENAMES, ReadRules, _resolve_target, deny_key, get_read_block_error, read_rules,
    read_rules_for_pass)
from terminal_backends.local import routed_terminal_base
from tools.terminal_tool_guards import _effective_local_run_env

if TYPE_CHECKING:
    from tools.builtin.files.operations import Shell
    from tools.builtin.files.search import Searcher

_SEARCH_SECONDS = 60
_CHECK_SECONDS = 1  # what a long engine run leaves, to check the rows of a run that was cut short
_FOLDS_CASE = sys.platform in ("darwin", "win32")  # as ``deny_key`` compares


class SearchCall:
    """One search: the paths it must not return (``refused``; None: the caller has no read rules), where the
    refused places are, and the ``deadline`` for all of it, hints included."""

    def __init__(self, refused: Optional[Callable[[str], bool]] = None) -> None:
        self.refused = refused
        self.deadline = time.monotonic() + _SEARCH_SECONDS
        self._below: dict[str, Optional[list[str]]] = {}
        self._behind_links: dict[str, list[str]] = {}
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

    def seconds(self, limit: float) -> int:
        """How long a command may take that would get ``limit`` on its own."""
        return max(1, math.ceil(min(limit, self.deadline - time.monotonic())))

    def below(self, shell: "Shell", root: str) -> Optional[list[str]]:
        """``refused_below``, asked once per root."""
        if root not in self._below:
            self._below[root] = refused_below(shell, root, self.rules or read_rules())
        return self._below[root]

    def behind_links(self, shell: "Shell", root: str, cwd: str, native: bool) -> list[str]:
        """``refused_behind_links`` below ``root`` for an rg that runs in ``cwd``, asked once per root."""
        root = os.path.join(cwd, root)
        if root not in self._behind_links:
            until = min(time.monotonic() + _LINK_SECONDS, self.deadline)
            found = (refused_behind_links(shell, root, self.rules or read_rules(), until)
                     if rg_follows_links(shell, cwd, native) else [])
            cwds, folder = (cwd, os.path.realpath(cwd)), root.rstrip("/")
            self._behind_links[root] = [place for place in found if not _hides_another(f"{folder}/{place}", cwds)]
        return self._behind_links[root]


def engine_seconds(deadline: float, limit: float) -> int:
    """How long an engine run may take when it and its read checks must end by ``deadline``, ``limit`` in all."""
    return max(1, math.ceil(deadline - time.monotonic() - (_CHECK_SECONDS if limit > 10 else 0)))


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


def _read_allowed(run: Callable[[int, int], _Rows], split: Callable[[str], tuple[list[tuple[str, str]], int]],
                  limit: int, call: SearchCall) -> tuple[_Rows, list[tuple[str, str]], int]:
    """``(last run, its first ``limit`` records the read rules allow, records left out as unreadable)``.
    ``run(fetch, timeout)`` runs the engine for its first ``fetch`` records. Refused ones (few: the engine
    skips what ``refused_below`` lists) are dropped before anything is counted or cut, and a longer
    list is read when they took places in it: whether a refused file matches must not show in a total, a page
    or a "truncated". The engine runs and the read checks together end by the call's deadline."""
    if call.expired():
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


# Past either, the check on every row has to do. A shell takes 128 KiB of command, and a path stands in it up to
# 3 times.
_LINK_SECONDS = 5
_LINK_CHARACTERS = 30_000
_FOLLOW_RE = re.compile(rb"^\s*(?:--follow|-[^-\s]*L.*)\s*$", re.MULTILINE)


def rg_follows_links(shell: "Shell", cwd: str, native: bool) -> bool:
    """Whether the user's ripgrep config may turn on ``--follow``; ``native``: rg is started without a shell.
    Only for files on this host: elsewhere the read rules cannot see where a link leads."""
    if not shell.host_fs:
        return False
    env = {**routed_terminal_base(), **shell.env.env} if native else _effective_local_run_env(shell.env)
    config = env.get("RIPGREP_CONFIG_PATH")
    try:
        return bool(config and _FOLLOW_RE.search(Path(cwd, config).read_bytes()))
    except OSError:
        return False


def _links_below(folder: str, until: float) -> list[str]:
    """The links below ``folder``, relative to it, the nearest first."""
    links: list[str] = []
    folders = collections.deque([""])
    while folders and time.monotonic() < until:
        inside = folders.popleft()
        try:
            with os.scandir(f"{folder}/{inside}") as entries:
                for entry in entries:
                    if entry.is_symlink():
                        links.append(inside + entry.name)
                    elif entry.is_dir(follow_symlinks=False):
                        folders.append(f"{inside}{entry.name}/")
        except OSError:  # rg cannot list it either
            continue
    return links


def _hides_another(path: str, cwds: Iterable[str]) -> bool:
    """Whether an exclusion of ``path`` would take another path along: rg takes its own directory off as bytes, so
    from ``/x`` it cannot tell ``/xhome/a`` from ``/x/home/a``."""
    for cwd in cwds:
        if path.startswith(cwd) and path != cwd and not cwd.endswith("/"):
            rest = path[len(cwd):]
            if os.path.lexists(cwd + (rest[1:] if rest[0] == "/" else f"/{rest}")):
                return True
    return False


def _without_links_out(tree: str, links: list[str], rules: ReadRules) -> list[str]:
    """What to exclude, relative to it, of the refused folder ``tree``: all of it ("") unless one of its ``links``
    leads out to something that can be read. Then everything but the way to those links."""
    def leads_out(path: str) -> bool:
        refused = rules.in_tree(os.path.realpath(path)) if os.path.isdir(path) else get_read_block_error(path, rules)
        return os.path.exists(path) and not refused

    out = {link for link in links if leads_out(os.path.join(tree, link))}
    if not out:
        return [""]
    way = {""} | {link[:at.start()] for link in out for at in re.finditer("/", link)}
    shut: list[str] = []
    for folder in way:
        try:
            names = os.listdir(os.path.join(tree, folder))
        except OSError:
            continue
        shut += [f"/{path}" for path in (f"{folder}/{name}".lstrip("/") for name in names) if path not in way | out]
    return shut


def refused_behind_links(shell: "Shell", root: str, rules: ReadRules, until: float) -> list[str]:
    """The refused files and folders an rg that follows links reaches through one, as the paths it prints,
    relative to ``root``. Without them it would read a refused file, and its rows, though dropped, would fill
    the page and stop rg before it reports a file it cannot open."""
    holders = {deny_key(folder) for place in (*rules.file_places, *rules.tree_places) for folder in place.parents}
    found: list[str] = []
    links: dict[str, list[str]] = {}

    def links_in(folder: str) -> list[str]:
        if folder not in links:
            links[folder] = _links_below(folder, until)
        return links[folder]

    start = os.path.realpath(root)
    todo = collections.deque([("", start, frozenset([start]))])  # (path to a folder, the real one, real folders above)
    while todo and len(found) * len(root) < _LINK_CHARACTERS and time.monotonic() < until:
        prefix, folder, above = todo.popleft()
        for link in links_in(folder):
            path = os.path.join(folder, link)
            if time.monotonic() >= until:
                break
            if any("\udc80" <= char <= "\udcff" for char in link):
                continue  # not UTF-8: its rows are dropped, and no argument can hold it
            if not os.path.exists(path):  # a link to nothing, or to itself
                continue
            target = os.path.realpath(path)
            if not os.path.isdir(target):
                found += [prefix + link] if get_read_block_error(path, rules) else []
                continue
            if rules.in_tree(target) or deny_key(target) in holders:
                places = refused_below(shell, path, rules)
                for place in [""] if places is None else [f"/{place}" for place in places]:
                    below = links_in(target + place) if os.path.isdir(target + place) else []
                    if time.monotonic() < until:  # else a link out may not have been seen
                        shut = _without_links_out(target + place, below, rules)
                        found += [prefix + link + place + rest for rest in shut]
            parts = link.split("/")
            parents = above.union(os.path.join(folder, *parts[:depth]) for depth in range(len(parts)))
            if target not in parents:  # rg does not follow a link to a folder it is in
                todo.append((f"{prefix}{link}/", target, parents | {target}))
    lengths = itertools.accumulate(len(root) + len(place) for place in found)
    return [place for place, length in zip(found, lengths) if length <= _LINK_CHARACTERS]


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


def _refused_in_glob(file_glob: str) -> list[str]:
    """rg globs that take back the refused names ``file_glob`` selects, and nothing else: a ``file_glob``
    outranks a file type. The last one lets the folders ``file_glob`` had selected in again, since no glob
    can mean files only."""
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
        for spelling in _refused_spellings():
            globs.update((f"!{folder}{_name_glob(both).encode('latin-1').decode('utf-8')}", None)
                         for both in sorted(_names_in_both(tokens[split:], spelling)))
    if texts is None or len(globs) > _MOST_GLOBS:
        globs = dict.fromkeys(f"!{name}" for name in refused_name_globs())
    return [*globs, f"{line}/"] if globs else []


# --- arguments ----------------------------------------------------------------------------------


def rg_refused_args(shell: "Shell", skip: dict[str, list[str]], file_glob: Optional[str],
                    call: Optional[SearchCall] = None, cwd: Optional[str] = None) -> list[str]:
    """rg arguments that leave out every refused name and, for each root in ``skip``, the places
    ``refused_below`` found there and, for ``call``, those behind links rg follows. They go behind the
    caller's ``file_glob``: the last matching glob decides. ``cwd`` is where rg runs, when that is not the
    session directory."""
    # The names are a file type, not a glob: a glob would also skip a readable folder of that name.
    args = [*(f"--type-add {shell.quote(f'refusedenv:{name}')}" for name in refused_name_globs()),
            "--type-not refusedenv"]
    globs = [("--glob", glob) for glob in _refused_in_glob(file_glob or "")]
    native = cwd is None and shell.native_read_enabled()
    cwd = cwd or shell.lookup_cwd() or shell.cwd
    if call:
        skip = {root: [*places, *call.behind_links(shell, root, cwd, native)] for root, places in skip.items()}
    cwds = [base for base in dict.fromkeys((cwd, os.path.realpath(cwd))) if base]
    for root, places in skip.items():
        for path in (path for place in places for path in sorted(_below(root, place))):
            # The first ``/`` anchors the glob at the start of the path and is not part of it.
            globs += [("--iglob" if _FOLDS_CASE else "--glob", f"!/{_rg_literal(form)}")
                      for form in _as_rg_matches(path, cwds)]
    return [*args, *(word for flag, glob in dict.fromkeys(globs) for word in (flag, shell.quote(glob)))]


def find_refused_prune(shell: "Shell", skip: dict[str, list[str]]) -> str:
    """find clause that skips every refused name and, for each root in ``skip``, its refused places."""
    flag = "-ipath" if _FOLDS_CASE else "-path"
    paths = [re.sub(r"([\[\]*?\\])", r"\\\1", path)
             for root, places in skip.items() for place in places for path in sorted(_below(root, place))]
    refused_paths = "".join(f"{flag} {shell.quote(path)} -o " for path in paths)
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
