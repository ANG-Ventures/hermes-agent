"""Content/file search collaborator for ``tools.builtin.files.operations``.

``Searcher`` takes a ``Shell`` collaborator (no mixin inheritance); module-level
helpers are pure (no I/O).
"""

import base64
import functools
import itertools
import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Collection, List, NamedTuple, Optional

from agent.file_safety import ReadRules, _guard_homes, get_read_block_error, read_rules
from agent.search_policy import SEARCH_PRUNE_DIR_NAMES
from gateway.status import get_process_start_time
import pm
from pm.user_facing import copies as terminal_tool_dirs
from terminal_backends.environment import env_uses_host_filesystem
from terminal_backends.local import (
    _IS_WINDOWS,
    _kill_process_group_posix,
    _make_run_env,
    _msys_to_windows_path,
)
from tools import context as tool_interrupt
from tools.builtin.files.held_cwd import unknown_cwd_error
from tools.builtin.files.models import (
    ExecuteResult, SearchMatch, SearchResult, named_files, normalize_search_pagination)
from tools.builtin.files.patterns import (
    _is_pcre2_only_syntax_error, _maybe_warn_line_oriented_newline_pattern, _pattern_has_regex_newline,
    _pattern_needs_pcre2)
from tools.builtin.files.refused import (
    _SEARCH_SECONDS, SearchCall, _allowed_before, _read_allowed, _Rows, engine_seconds, find_operand,
    find_refused_prune, refused_name_globs, rg_refused_args, run_command)
from tools.terminal_tool_guards import _effective_local_run_env

if TYPE_CHECKING:
    from tools.builtin.files.operations import Shell

_HOME = str(Path.home())

_MACOS_TCC_PROTECTED_HOME_DIRS = (
    "Desktop", "Documents", "Downloads", "Library", "Movies", "Music", "Pictures",
)


def _macos_protected_search_exclusions(
    path: str, *, cwd: Optional[str] = None, home: Optional[str] = None, platform: Optional[str] = None,
) -> list[str]:
    """Protected home dirs (relative to ``path``) below a broad macOS search root.

    Only an ANCESTOR search (``$HOME``, ``/Users``) gets exclusions, so recursive
    tools never trigger unattended TCC prompts; a search rooted inside a
    protected dir stays allowed.
    """
    if (platform or sys.platform) != "darwin":
        return []
    root = Path(path).expanduser()
    if not root.is_absolute():
        root = Path(cwd or os.getcwd()) / root
    root = Path(os.path.normpath(str(root)))
    home_path = Path(os.path.normpath(str(Path(home or Path.home()).expanduser())))
    exclusions: list[str] = []
    for dirname in _MACOS_TCC_PROTECTED_HOME_DIRS:
        try:
            relative = (home_path / dirname).relative_to(root)
        except ValueError:
            continue
        if relative.parts:
            exclusions.append(relative.as_posix())
    return exclusions


# --- Filename-walk admission: one walk per (backend, root) at a time --------------

_FILENAME_SEARCH_ADMISSION = threading.Condition()
_ACTIVE_FILENAME_SEARCH_ROOTS: set[tuple[str, str, str]] = set()
_FILENAME_SEARCH_WAIT_SECONDS = 0.05


def _normalized_filename_search_root(env: Any, root: str, cwd: str) -> str:
    """Normalize a filename-walk root without resolving remote paths locally."""
    if env_uses_host_filesystem(env):
        if _IS_WINDOWS:
            root = _msys_to_windows_path(root)
            cwd = _msys_to_windows_path(cwd)
        if not os.path.isabs(root):
            root = os.path.join(cwd, root)
        return os.path.normcase(os.path.abspath(os.path.normpath(root)))
    if not posixpath.isabs(root):
        root = posixpath.join(cwd, root)
    return posixpath.normpath(root)


# A file-name walk rooted at one of these lists every file under it before -g filters a name (Studio
# 24 h, 2026-11-21: 30 such searches = 5,341 cpu-s, 0.062 cores, 1-7 min each). os.pathsep-separated;
# "off" or empty turns the refusal off. A "~" entry is expanded only for a local backend.
HEAVY_FILENAME_ROOTS_ENV = "HERMES_FILE_SEARCH_HEAVY_ROOTS"
HEAVY_FILENAME_ROOTS_DEFAULT = os.pathsep.join(("/", "~", "/Volumes/fleet-scratch", "/Volumes/fleet-scratch/tmp"))
_HEAVY_FILENAME_ROOT_REFUSAL = (
    "File search refused: a file-name search rooted at {root} walks every file under it (24 h on the "
    "Studio: 0.062 cores, 1-7 min a search). Narrow 'path' to the dir you wrote it in (your card's dir, "
    "one clone, one state/<sub> dir), or for a top-level name run `ls {root}` or `find {root} -maxdepth 2 "
    "-name '<glob>'`; a deliberate full walk: terminal `HERMES_FULL_WALK=1 rg --files -g '<glob>' {root}`. "
    "Off switch: " + HEAVY_FILENAME_ROOTS_ENV + "=off.")


def _heavy_filename_root(env: Any, roots: list[str], cwd: str) -> Optional[str]:
    """The first root that is a configured heavy filename-walk root, else None (t_31e5ab30)."""
    spec = os.environ.get(HEAVY_FILENAME_ROOTS_ENV, HEAVY_FILENAME_ROOTS_DEFAULT).strip()
    if spec.lower() in ("", "off"):
        return None
    local = env_uses_host_filesystem(env)
    heavy = {_normalized_filename_search_root(env, os.path.expanduser(x) if local else x, cwd)
             for x in spec.split(os.pathsep) if x and (local or not x.startswith("~"))}
    return next((r for r in roots if _normalized_filename_search_root(env, r, cwd) in heavy), None)


def _filename_search_root_keys(env: Any, roots: list[str], cwd: str) -> tuple[tuple[str, str, str], ...]:
    """Unique backend/root admission keys in deterministic order."""
    env_type = type(env)
    return tuple(sorted({
        (env_type.__module__, env_type.__qualname__, _normalized_filename_search_root(env, root, cwd))
        for root in roots}))


def _acquire_filename_search_roots(keys: tuple[tuple[str, str, str], ...]) -> bool:
    """Atomically claim every key, polling for thread-scoped interruption."""
    with _FILENAME_SEARCH_ADMISSION:
        while any(key in _ACTIVE_FILENAME_SEARCH_ROOTS for key in keys):
            if tool_interrupt.is_interrupted():
                return False
            _FILENAME_SEARCH_ADMISSION.wait(_FILENAME_SEARCH_WAIT_SECONDS)
            if tool_interrupt.is_interrupted():
                return False
        if tool_interrupt.is_interrupted():
            return False
        return tool_interrupt.run_if_not_interrupted(lambda: _ACTIVE_FILENAME_SEARCH_ROOTS.update(keys))


def _release_filename_search_roots(keys: tuple[tuple[str, str, str], ...]) -> None:
    """Release a completed walk and leave no idle per-root state behind."""
    with _FILENAME_SEARCH_ADMISSION:
        _ACTIVE_FILENAME_SEARCH_ROOTS.difference_update(keys)
        _FILENAME_SEARCH_ADMISSION.notify_all()


_ADMISSION_INTERRUPTED_ERROR = (
    "File search was interrupted while waiting for another filename "
    "search on the same root. Retry when ready.")

_SEARCH_TIMEOUT_MARKER_RE = re.compile(r"\n?\[Command timed out after \d+s\]\s*$")


def _search_stdout_and_limit(result: ExecuteResult) -> tuple[str, Optional[str]]:
    """Return stdout cleaned for parsing and a limit reason for search timeouts."""
    if result.exit_code == 124:
        return _SEARCH_TIMEOUT_MARKER_RE.sub("", result.stdout), "search_timeout"
    return result.stdout, None


def _missing_session_cwd_error(cwd: str, path: str) -> str:
    """Refusal for a search that needs a session directory that is gone (same family as
    ``Shell.run``'s ``cwd_error``): names the directory and the way out."""
    return (f"working directory {cwd!r} does not exist or is not accessible on the active terminal "
            f"backend (check terminal.cwd or the session cwd); {path!r} is resolved against it and "
            "was not searched. Pass an absolute path, or cd to an existing directory with the terminal tool first.")


def _bundled_rg() -> Optional[str]:
    """Hermes's pinned ripgrep, forward-slashed for the shell transports, or None."""
    try:
        installed = pm.installed_package("ripgrep")
        binary = installed.binary if installed is not None else None
        if binary is not None:
            # An absolute path bypasses the terminal PATH. Apply the same MSIX
            # directory swap so the external bash can launch our pinned rg.
            dirs = terminal_tool_dirs([str(binary.parent)])
            if not dirs:
                return None
            binary = Path(dirs[0]) / binary.name
    except (OSError, RuntimeError, ValueError):
        return None
    return str(binary).replace("\\", "/") if binary is not None and binary.is_file() else None


# --- Result rows: file names end in a NUL, the one byte a name cannot hold ------------
#
# A name can hold a newline, ``:9:`` or ``-9-``. Read as lines, a refused ``vault/a<newline>b.txt``
# came back as an allowed ``b.txt`` with its matching line. So every engine ends names with a NUL,
# and both transports hand back ``NUL rows NUL NUL stderr``: stderr never joins a name.

# Between context groups. grep prints a run of them, also before its first row, for matches ``-I`` holds back.
_SEPARATORS_RE = re.compile(r"\A(?:--\n)+")
_SWAP_NUL_NEWLINE = "LC_ALL=C tr '\\000\\012' '\\012\\000'"
# Pinned for rows: a user's ripgrep config could color names, change their separator or group them.
# ``--crlf --no-crlf`` is ripgrep's only way to undo ``--null-data``, which ends rows in a NUL too.
_RG_ROW_FLAGS = ["--null", "--crlf", "--no-crlf", "--color=never", "--path-separator", "''", "--context-separator=--"]
_LINE_BYTES = 2000
_SORTED_HERE = 20_000  # file names
_TERM_SECONDS = 0.25  # between TERM and KILL for an rg that is out of time: it has nothing to clean up
# Longest path a file can be opened by. A longer "name" is a row that lost its NUL and ran into the next.
_PATH_BYTES = 4096


def _head_records(limit: int, nul: bool) -> str:
    """Pipe stage keeping the first ``limit`` names (``nul``) or ``name NUL rest newline`` rows. No ``head -z``
    on BSD, so NUL and newline trade places: a newline inside a name is never counted. Swapped, a line of
    rows runs from one name's end to the next, so ``limit`` rows are ``limit + 1`` lines and the last is a
    name with nothing behind it, which ``_split_rows`` drops."""
    return f"{_SWAP_NUL_NEWLINE} | head -n {limit if nul else limit + 1} | {_SWAP_NUL_NEWLINE}"


def _swapped_names(paths: list[str]) -> str:
    """``paths`` as stdin for ``_SWAP_NUL_NEWLINE``, which turns it into NUL-separated names. Sent as lines
    because some backends carry stdin in a heredoc, which drops NULs and ends in a newline of its own."""
    return "\n".join(path.replace("\n", "\0") for path in paths)


def _rows_command(pipeline: str) -> str:
    """Shell command printing ``NUL <stdout of pipeline> NUL NUL <its stderr>`` with the pipeline's exit
    code. The first NUL fences off what the backend's shell prints before; ``set +x`` keeps a trace
    out of the rows."""
    return (f"( set +x; set -o pipefail; printf '\\000'; __e=$( {{ {pipeline} >&3; }} 2>&1 ); __rc=$?; "
            f"printf '\\000\\000%s' \"$__e\"; exit $__rc ) 3>&1")


def _read_rows(result: ExecuteResult, tool: str = "") -> _Rows:
    """Take a ``NUL rows NUL NUL stderr`` reply apart. The last double NUL is the fence: stderr holds no
    NUL, while a name may end in a newline. ``tool="rg"`` tags stderr lines, which old rg prints bare."""
    stdout, limit_reason = _search_stdout_and_limit(result)
    code = result.exit_code
    if result.cwd_error and "\0" not in result.cwd_error:  # a NUL: the command ran, so this quotes its output
        return _Rows("", "", code, limit_reason, error=f"Search failed: {result.cwd_error}")
    _noise, start, body = stdout.partition("\0")
    if not start:
        if code in _SHELL_EXEC_FAILURE_CODES:
            return _Rows("", "", code, limit_reason)
        # Never quoted: without its NULs the output may show what the read rules refuse.
        broken = stdout.strip() and code not in (124, 130)
        return _Rows("", "", code, limit_reason, error=(
            f"Search failed (exit {code}): the terminal backend returned output without the NUL bytes that "
            "separate file names, so it cannot be read safely.") if broken else None)
    text, fence, err = body.rpartition("\0\0")
    if not fence:  # stopped before the end
        text, err = body, ""
    return _Rows(text, _tag_rg_stderr(err) if tool == "rg" else err, code, limit_reason)


def _split_names(text: str) -> list[str]:
    """NUL-terminated names; what follows the last NUL was cut off and is no name."""
    return text.split("\0")[:-1]


def _path_order(path: str) -> list[str]:
    """Sorts as ``rg --sort=path`` does, folder by folder."""
    return [part for part in path.split("/") if part not in ("", ".")]


def _split_rows(text: str, root: str = "") -> tuple[list[tuple[str, str]], int]:
    """``([(path, rest of the line)], rows left out)`` from ``path NUL rest newline`` output. The lines
    rg prints without a name (its binary-file notice, the ``--`` between context groups) are removed:
    left in place, they would become part of the next path and hide it from the read check. rg starts
    every path with the search ``root`` as given, so a row that does not is left out, never guessed at.
    A notice in a wording not known here differs from a file merely named like one: behind it the next
    path starts, with ``root``. No ``root`` (grep, rg counts): the rows hold no notice."""
    notice = re.compile(rf"inary file.* \(found [^\n]*\)\n(?:--\n)*{re.escape(root)}", re.DOTALL)
    path, *pieces = text.split("\0")
    path = _SEPARATORS_RE.sub("", path)
    if pieces and not pieces[-1].rstrip("\n"):
        pieces.pop()  # the name ``_head_records`` stopped at (``cut`` may have ended its line)
    rows: list[tuple[str, str]] = []
    unreadable = 0
    for piece in pieces:
        rest, _, following = piece.partition("\n")
        if (path and path.startswith(root) and len(path.encode("utf-8", "replace")) <= _PATH_BYTES
                and not (root and notice.search(path))):  # a notice not recognised below
            rows.append((path, rest))
        else:
            unreadable += 1
        if "inary file" in following:
            name = re.escape(path)
            following = re.sub(
                rf"\A(?:{name}: (?:WARNING: stopped searching binary file after match|binary file matches)"
                rf"|WARNING: stopped searching binary file {name} after match|Binary file {name} matches)"
                r" \(found [^\n]*\n", "", following)
        path = _SEPARATORS_RE.sub("", following)
    return rows, unreadable


def _tag_rg_stderr(text: str) -> str:
    """Prefix every rg stderr line with ``rg: `` (old rg prints per-file errors
    bare, and ``<file>-<N>-<rest>: ... (os error 13)`` is byte-identical to a
    context line once merged into stdout)."""
    return "\n".join(ln if ln.startswith("rg: ") else f"rg: {ln}"
                     for ln in text.splitlines() if ln.strip())


# One unreadable-path diagnostic, in every shape the search lanes produce:
#   rg:   ``rg: <path>: Permission denied (os error 13)``
#   rg modified-sort walk: ``rg: <path>: IO error for operation on <path>: Permission denied (os error 13)``
#   grep: ``grep: <path>: Permission denied`` (no ``(os error N)`` suffix)
#   find: ``find: '<path>': Permission denied`` (pruned grep lane; GNU find quotes the
#         path with ASCII ``'`` or, in a UTF-8 locale, with typographic quotes)
# The ``(os error N)`` suffix is ripgrep's Rust io::Error spelling, so it is optional.
# The tool prefix is required: the shell's own ``bash: <path>/rg: Permission denied``
# (the engine binary itself is not executable) is a failed invocation, not a skip.
_PERMISSION_DENIED_RE = re.compile(
    r"^(?P<tool>rg|grep|find): (?P<path>.+?): "
    r"(?:IO error for operation on .+?: )?Permission denied(?: \(os error \d+\))?$")


_SHELL_EXEC_FAILURE_CODES = frozenset({126, 127})
# busybox grep: ``find -exec`` folds its exit code, so without this it reads as "no matches".
_NO_NULL_OPTION_RE = re.compile(r"^grep: (?:unrecognized|unknown|invalid|illegal) option.*null", re.MULTILINE)

# The native rg runner keeps at most this much stderr (a huge tree of unreadable dirs
# would otherwise be held in memory whole) and appends one tally line for the rest.
_STDERR_RETAIN_BYTES = 64 * 1024
# ... and this much stdout: rows are short, so more means output that never ends a record.
_STDOUT_RETAIN_BYTES = 64 * 1024 * 1024
_OMITTED_DIAGNOSTICS_RE = re.compile(r"^rg: \.\.\. (\d+) more diagnostic line\(s\) omitted$")


def _omitted_diagnostics_line(count: int) -> str:
    return f"rg: ... {count} more diagnostic line(s) omitted"


# Lines that report nothing about a path: ripgrep's own log (``--debug`` in a config), what grep says of a pattern
# and find of an expression (``-path home//`` "will not match anything").
_LOG_LINE_RE = re.compile(r"^rg: (?:ERROR|WARN|INFO|DEBUG|TRACE)\|")
_WARNING_RE = re.compile(r"^(?:grep|find): warning: ")
_DENIED_END_RE = re.compile(r": Permission denied(?: \(os error \d+\))?$")
_UNSHOWN_ERROR = "its text is not shown because it may name a file the read rules refuse"


class _Diagnostics(NamedTuple):
    """An engine's stderr as counts. It keeps no text and no path: a file name can imitate a whole engine
    message, so no reading of that text can tell which names the read rules refuse."""
    skipped: int  # unreadable paths
    errors: int  # everything else

    @property
    def permission_only(self) -> bool:
        """Only unreadable paths were reported: a partial success, since the tool still emits results for
        the readable remainder, not a broken invocation like a bad glob or regex."""
        return bool(self.skipped) and not self.errors


def _read_diagnostics(text: str, roots: Collection[str]) -> _Diagnostics:
    """Count what an engine's stderr reports. A message about a path starts ``<tool>: <root>``, with the
    search root as given; lines after it that do not are the rest of a name that holds a newline (or of a
    regex error). An odd name can still make a count wrong, never show."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    omitted = sum(int(m.group(1)) for line in lines if (m := _OMITTED_DIAGNOSTICS_RE.match(line)))
    starts = re.compile(rf"^(?:rg|grep|find): ['\u2018]?(?:{'|'.join(re.escape(r.split(chr(10))[0]) for r in roots)})")
    messages: list[list[str]] = []
    for line in lines:
        if _OMITTED_DIAGNOSTICS_RE.match(line) or _LOG_LINE_RE.match(line) or _WARNING_RE.match(line):
            continue
        if messages and not starts.match(line):
            messages[-1].append(line)
        else:
            messages.append([line])
    # rg reports a directory twice when it sorts.
    denied = {"\n".join(message) for message in messages if _DENIED_END_RE.search(message[-1])}
    errors = sum(not _DENIED_END_RE.search(message[-1]) for message in messages)
    return _Diagnostics(len(denied) + (omitted if denied else 0), errors)


def _engine_failure(exit_code: int) -> str:
    """Why a run failed, in the tool's own words."""
    if exit_code in _SHELL_EXEC_FAILURE_CODES:
        return f"the search engine could not be started (exit {exit_code})"
    return f"the search engine reported an error (exit {exit_code}); {_UNSHOWN_ERROR}"


def _path_errors_warning(count: int) -> str:
    return f"The search reported {count} error(s); results may be incomplete ({_UNSHOWN_ERROR})."


def _skipped_unreadable_warning(count: int) -> str:
    return (f"Skipped {count} unreadable path(s) with restricted permissions. Results may be incomplete; "
            "fix permissions or run as a user that can read them to include them.")


def _prepend_skipped_paths_warning(skipped: int, existing: Optional[str]) -> Optional[str]:
    """Warning about the skipped unreadable paths, prepended to any existing warning."""
    if not skipped:
        return existing
    warning = _skipped_unreadable_warning(skipped)
    return warning if not existing else f"{warning} {existing}"


_PERMISSION_SEARCH_HINT = "Nothing matched in the readable part of the search scope."


def _merge_child_warnings(children: list[SearchResult], has_results: bool) -> list[str]:
    """Combine per-root search warnings into one list: the skipped-path sentences collapse
    into one sentence with the summed count, the
    rest of the text is deduplicated in order. The nothing-matched hint is dropped once
    any root produced results."""
    total, rest = 0, []
    for child in children:
        if not child.warning:
            continue
        warning = child.warning
        if child.skipped_count:
            total += child.skipped_count
            warning = warning.replace(_skipped_unreadable_warning(child.skipped_count), "\0")
        for piece in warning.split("\0"):
            piece = piece.strip()
            if has_results:
                piece = piece.replace(_PERMISSION_SEARCH_HINT, "").strip()
            if piece and piece not in rest:
                rest.append(piece)
    return [_skipped_unreadable_warning(total), *rest] if total else rest


_FIND_MODIFIED_ORDER_ERROR = (
    "Exact modification-time order requires GNU find with "
    "-printf support; install ripgrep 14+ or use order='discovery'.")


def _find_exit_verdict(exit_code: int, raw_files: list[str], diagnostics: _Diagnostics,
                       fetch_limit: int, order: str) -> tuple[Optional[SearchResult], Optional[str]]:
    """``(terminal result or None, warning)`` for a bounded find run.

    Exit 141 is benign only when the payload proves head closed the pipe at the
    bound. find exits 1 when traversal hit unreadable dirs (EACCES) but still prints
    what it could read: a partial success. Exit 1 with no
    payload is a real failure unless every diagnostic is such a skip (bad expressions
    and BSD find's missing -printf also exit 1)."""
    bounded_sigpipe = exit_code == 141 and len(raw_files) >= fetch_limit
    if exit_code not in {0, 1, 124} and not bounded_sigpipe:
        if order == "modified":
            return SearchResult(error=_FIND_MODIFIED_ORDER_ERROR), None
        return SearchResult(error="File search failed while running bounded find traversal."), None
    warning = _prepend_skipped_paths_warning(diagnostics.skipped, None)
    if exit_code != 1:
        return None, warning
    if not raw_files and diagnostics.permission_only:
        return SearchResult(total_count=0, warning=f"{warning} {_PERMISSION_SEARCH_HINT}",
                            skipped_count=diagnostics.skipped), None
    if not raw_files:
        if order == "modified":
            return SearchResult(error=_FIND_MODIFIED_ORDER_ERROR), None
        return SearchResult(error=("File search failed while running bounded find traversal: "
                                   f"{_engine_failure(exit_code)}.")), None
    # A non-permission diagnostic (a dir removed mid-walk) must not be reported as a permission problem.
    if diagnostics.errors:
        return None, _path_errors_warning(diagnostics.errors) + (f" {warning}" if warning else "")
    return None, warning or ("find traversal skipped one or more unreadable paths (restricted "
                             "permissions); results are partial.")


def _drain_records(pipe, ends: tuple[bytes, ...], limit: int, chunks: list[bytes], bounded: threading.Event,
                   overflow: threading.Event) -> None:
    """Read ``pipe`` until ``limit`` records (then ``bounded``), ``_STDOUT_RETAIN_BYTES`` (then ``overflow``)
    or EOF. A record ends once each of ``ends`` was seen in turn: a row is a name up to its NUL, then
    the rest up to a newline. Each byte is looked at once, however long a record is."""
    kept = seen = 0
    while chunk := pipe.read1(65536):
        at = 0
        while at := chunk.find(ends[seen], at) + 1:
            seen = (seen + 1) % len(ends)
            limit -= not seen
            if limit <= 0:
                chunks.append(chunk[:at])
                bounded.set()
                return
        chunks.append(chunk)
        kept += len(chunk)
        if kept >= _STDOUT_RETAIN_BYTES:
            overflow.set()
            return


def _drain_stderr_capped(pipe, chunks: list[bytes], omitted: list[int]) -> None:
    """Read ``pipe`` to EOF (rg must never block on a full stderr pipe) but keep only the
    first ``_STDERR_RETAIN_BYTES``; the first line is always kept so a lone huge diagnostic
    still names the failure. ``omitted[0]`` counts the dropped lines. Past the cap the first
    non-permission line is still kept, so a real failure behind a flood of permission
    errors is never classified as a permission-only partial success."""
    kept = 0
    kept_other = False
    for raw in pipe or ():
        if chunks and kept + len(raw) > _STDERR_RETAIN_BYTES:
            line = raw.decode("utf-8", "replace").strip()
            if not kept_other and line and not _PERMISSION_DENIED_RE.match(line):
                chunks.append(raw)
                kept_other = True
                continue
            omitted[0] += 1
            continue
        chunks.append(raw)
        kept += len(raw)


# What follows the name in a content row: ``<line>:<match>`` or ``<line>-<context>``.
_ROW_RE = re.compile(r"(\d+)([:-])(.*)", re.DOTALL)

# Output-mode → engine flag (identical for rg and grep).
_OUTPUT_MODE_FLAGS = {"files_only": "-l", "count": "-c"}
# A match row shows at most this many characters of its line (see _parse_search_output).
_PREVIEW_CHARS = 500
# Long rows re-read per search so each previews the text around its match, not the line's start.
_MATCH_WINDOW_ROWS = 20


def _match_window(segment: str, half: int, span: int) -> Optional[str]:
    """The preview from one ``_window_long_matches`` reply (``<match offset in window>`` then the
    window's bytes in base64, starting ``span`` bytes before the match unless the file starts
    sooner): the matched line only, ``half`` characters either side of the match start, partial
    UTF-8 characters at the cut edges dropped. None for an incomplete reply, a line short enough
    that the head preview already shows all of it, or a window that is not text (NUL bytes)."""
    rel, _, b64 = segment.strip().partition("\n")
    try:
        raw = base64.b64decode("".join(b64.split()), validate=True)
    except ValueError:
        return None
    if not rel.isdigit() or int(rel) > len(raw):
        return None
    pre, post = raw[:int(rel)], raw[int(rel):]
    line_start, line_end = pre.rfind(b"\n") + 1, post.find(b"\n")
    before = pre[line_start:].decode("utf-8", "ignore")
    after = (post if line_end < 0 else post[:line_end]).decode("utf-8", "ignore")
    whole_line = (line_start > 0 or int(rel) < span) and (line_end >= 0 or len(raw) < 2 * span)
    if "\0" in before + after or (whole_line and len(before + after.rstrip("\r")) <= _PREVIEW_CHARS):
        return None
    lead = "..." if len(before) > half or (line_start == 0 and int(rel) == span) else ""
    return lead + before[-half:] + after[:2 * half - min(len(before), half)] + "..."


def _parse_search_output(rows: _Rows, records: list[tuple[str, str]], unreadable: int, output_mode: str,
                         limit: int, offset: int, context: int, warning: Optional[str] = None,
                         fetch_limit: Optional[int] = None, *, diagnosed: _Diagnostics,
                         rejected_input: Callable[[], Optional[str]]) -> SearchResult:
    """Turn what ``_read_allowed`` kept of an rg/grep run into a SearchResult (shared by both engines).
    Exit codes: 0=matches, 1=none, 2=error — but both tools return 2 on PARTIAL
    errors (one unreadable file), so an error is surfaced only when exit==2 AND no
    usable payload remains. ``warning`` is attached to files_only/content results.
    ``rejected_input`` says, after such an error, which of the caller's inputs the engine cannot read."""
    diagnostics, limit_reason = rows.diagnostics, rows.limit_reason
    if rows.error:
        return SearchResult(error=rows.error, total_count=0)
    if rows.exit_code in _SHELL_EXEC_FAILURE_CODES:
        # The shell could not run the engine at all (126 not executable, 127 not found).
        return SearchResult(error=f"Search failed: {_engine_failure(rows.exit_code)}", total_count=0)
    if not rows.text and _NO_NULL_OPTION_RE.search(diagnostics):
        return SearchResult(total_count=0, error=(
            "Search failed: this backend's grep has no --null option, so file names cannot be told apart "
            "from matches safely. Install ripgrep there."))
    if rows.exit_code == 2 and not records and not unreadable:
        if diagnosed.permission_only:
            # Pure unreadable-path failure: rg read nothing but the invocation was
            # sound. Degrade to an explicit empty result instead of failing.
            warning = _prepend_skipped_paths_warning(diagnosed.skipped, warning)
            if _PERMISSION_SEARCH_HINT not in (warning or ""):
                warning = f"{warning} {_PERMISSION_SEARCH_HINT}"
            return SearchResult(total_count=0, warning=warning, skipped_count=diagnosed.skipped)
        return SearchResult(error=f"Search failed: {rejected_input() or _engine_failure(2)}", total_count=0)
    skipped = diagnosed.skipped
    skipped_warning = _prepend_skipped_paths_warning(skipped, None)
    # A non-permission error beside the skips (a path removed mid-search) is reported too, not
    # folded into the permission warning.
    if rows.exit_code == 2 and diagnosed.errors:
        error_warning = _path_errors_warning(diagnosed.errors)
        skipped_warning = f"{error_warning} {skipped_warning}" if skipped_warning else error_warning
    if skipped_warning:
        warning = skipped_warning if not warning else f"{skipped_warning} {warning}"
    # 141: the native reader stopped at its byte bound.
    cut_short = bool(limit_reason) or rows.exit_code == 141
    # The pipeline fetches one row past the page, so a longer list means more exist.
    if output_mode == "files_only":
        names = [name for name, _ in records]
        return SearchResult(
            files=names[offset:offset + limit], total_count=len(names),
            truncated=len(names) > offset + limit or bool(limit_reason) or rows.exit_code == 141,
            limit_reason=limit_reason, warning=warning, skipped_count=skipped)
    cut_short = cut_short or (fetch_limit is not None and len(records) + unreadable >= fetch_limit)
    if output_mode == "count":
        counted = [(path, int(n)) for path, n in records if n.isdigit()]
        unreadable += len(records) - len(counted)
        counts = dict(counted[:offset + limit])
        return SearchResult(
            counts=dict(list(counts.items())[offset:]), total_count=sum(counts.values()),
            truncated=len(counted) > offset + limit or cut_short, limit_reason=limit_reason,
            warning=_unreadable_rows_warning(unreadable, warning), skipped_count=skipped)
    matches = []
    for path, rest in records:
        m = _ROW_RE.match(rest)
        if m is None:
            unreadable += 1
        elif m.group(2) == ":" or context > 0:
            matches.append(SearchMatch(path=path, line_number=int(m.group(1)), content=m.group(3)[:_PREVIEW_CHARS]))
    total = len(matches)
    return SearchResult(
        matches=matches[offset:offset + limit], total_count=total,
        truncated=total > offset + limit or cut_short, limit_reason=limit_reason,
        warning=_unreadable_rows_warning(unreadable, warning), skipped_count=skipped,
    )


def _unreadable_rows_warning(count: int, warning: Optional[str]) -> Optional[str]:
    if not count:
        return warning
    note = f"{count} result row(s) could not be read and were left out."
    return f"{warning} {note}" if warning else note


_HIDDEN_MATCH_BOUND = 1000  # files; a list this long proves nothing about the rest


def _posix_roots(roots: list[str]) -> bool:
    """Darwin-only: every root is POSIX-shaped (no drive letter / backslash)."""
    return sys.platform == "darwin" and all(
        not re.match(r"^[A-Za-z]:[\\/]", root) and "\\" not in root for root in roots)


def _find_literal_path_expressions(roots: list[str]) -> list[str]:
    """Escape each search root for find's ``-path`` test, which matches its PATTERN
    (glob) against the path find echoes — the operand verbatim. The operand reaches
    the shell already single-quoted; ``-path`` must compare literally, so ``*?[]``
    in a root's own name need escaping (a directory literally named ``a[1]`` must
    be excluded by identity, not treated as a character class). Backslashes are
    left alone: find does not read them as escapes inside a bracket-free pattern,
    and doubling them would break matching on backslash-shaped roots."""
    return [re.sub(r"([*?\[\]])", r"\\\1", root) for root in roots]


class Searcher:
    """File-name and content search via rg with find/grep fallbacks, backed by a ``Shell``."""

    def __init__(self, shell: "Shell") -> None:
        self.shell = shell
        self._rg_modified_capability: dict[str, Optional[str]] = {}
        self._remote_home: Optional[str] = None

    def search(self, pattern: str, path: str = ".", target: str = "content",
               file_glob: Optional[str] = None, limit: int = 50, offset: int = 0,
               output_mode: str = "content", context: int = 0,
               order: str = "discovery", call: Optional[SearchCall] = None, asked: Optional[str] = None,
               root_of: Callable[[str], str] = lambda path: path) -> SearchResult:
        """Search for content (regex, ``target="content"``) or files (glob,
        ``target="files"``). Paths that ``call`` refuses leave no trace in the result. ``asked`` is what the model
        wrote where ``path`` is already resolved: only that is split into several paths, and ``root_of`` judges and
        resolves each (``PermissionError`` when it is refused)."""
        if "\0" in f"{pattern}{path}{file_glob}{asked}":  # no argument can hold one, and bash drops it from its stdin
            raise ValueError("embedded null byte")
        call = call or SearchCall()
        offset, limit = normalize_search_pagination(offset, limit)
        if target == "files" and order not in {"discovery", "modified"}:
            return SearchResult(
                error=(f"Invalid file search order {order!r}; expected "
                       "'discovery' or 'modified'."))
        asked, path = path if asked is None else asked, self.shell.expand_path(path)
        probe = self._path_exists_probe(path)
        exists_probe = probe.stdout
        if probe.cwd_error:
            return SearchResult(error=probe.cwd_error)
        if "exists" not in exists_probe and "not_found" not in exists_probe:
            return SearchResult(error=(f"Terminal environment unavailable: could not stat {path} "
                                       "(the sandbox may still be starting or was removed). Retry shortly."))
        if "not_found" in exists_probe:
            # Models often pass several paths in one string: search the parts that exist.
            multi = self._try_multi_path_search(
                pattern, asked, target, file_glob, limit, offset, output_mode, context, order, call, root_of)
            if multi is not None:
                return multi
            return self._path_not_found_result(path)
        result = self._dispatch_search(pattern, path, target, file_glob, limit, offset,
                                       output_mode, context, order, call)
        # Uncut answers get this from the tool's ``complete`` line, which a warning would suppress.
        if target != "files" and (result.truncated or offset):
            self._add_hidden_note(result, pattern, path, file_glob, call)
        exclusions = self._macos_search_exclusions(path)
        if exclusions and not result.error:
            skipped = ", ".join(item.split("/")[-1] for item in exclusions)
            protected = (
                "Skipped macOS protected folders during broad search to avoid "
                f"an unattended privacy prompt: {skipped}. Search a protected "
                "folder directly when access is intentional.")
            result.warning = f"{result.warning} {protected}" if result.warning else protected
        return result

    _RG_VERSION_RE = re.compile(
        r"(?m)^ripgrep\s+((?:0|[1-9]\d*))\."
        r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
        r"(?:-(?:(?:0|[1-9]\d*)|(?:[0-9A-Za-z-]*[A-Za-z-]"
        r"[0-9A-Za-z-]*))(?:\.(?:(?:0|[1-9]\d*)|"
        r"(?:[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)))*)?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
        r"(?:\s+\(rev [^)]+\))?\s*$")

    def _modified_rg_capability_error(self, executable: str) -> Optional[str]:
        """Cached actionable error unless rg can sort exactly (full SemVer, >= 14)."""
        if executable in self._rg_modified_capability:
            return self._rg_modified_capability[executable]
        result = self.shell.run(f"{self._quote_executable(executable)} --version", cwd=self.shell.lookup_cwd(), timeout=10)
        match = self._RG_VERSION_RE.search(result.stdout or "")
        if result.exit_code == 0 and match and int(match.group(1)) >= 14:
            error = None
        else:
            error = ("Exact modification-time order requires ripgrep 14 or newer; "
                     "upgrade ripgrep or use order='discovery'.")
        self._rg_modified_capability[executable] = error
        return error

    # --- native rg transport (local POSIX) --------------------------------------

    def _rg_spawn_cwd(self, args: list[str]) -> tuple[str, Optional[str]]:
        """Where a native rg starts, and the refusal when there is no right place: the session
        directory while it can be entered (Popen would fail in a missing one before rg starts).
        Once it is gone, roots (they follow the last ``--``) decide: absolute ones do not need it
        and run from "/"; a relative one is refused here as well as in ``_path_exists_probe``,
        because the directory can vanish between that probe and this spawn (a filename search
        waits for its root in between), and it must never be searched under "/" or an ancestor,
        where it would find a namesake."""
        cwd, usable = self.shell.session_cwd_usable()
        if usable:
            return cwd, None
        roots = args[len(args) - args[::-1].index("--"):] if "--" in args else []
        relative = [root for root in roots if not os.path.isabs(root)] if roots else ["."]
        return "/", (_missing_session_cwd_error(cwd, relative[0]) if relative else None)

    def _run_rg_native(self, argv: list[str], fetch_limit: int, timeout: float,
                       merge_stderr: bool = False, nul: bool = False) -> ExecuteResult:
        """Run ``argv`` (shell-quoted rg words) natively and stop reading after
        ``fetch_limit`` result rows (``nul``: NUL-terminated names) — the ``| head -n`` of
        the shell pipeline without the two bash spawns. ``shlex.split`` undoes the escaping
        the builders apply for the shell path, so both transports see identical arguments. Exit code and
        stdout follow the shell contract (rg 0/1/2; 124 on timeout with partial
        output; 130 on interrupt; 141 past ``_STDOUT_RETAIN_BYTES``), so the parser is
        shared. Once the bound is reached rg is killed like ``head`` closing the pipe would.
        ``merge_stderr`` is for real searches: the reply is ``NUL stdout NUL NUL stderr``, as
        ``_rows_command`` prints it (diagnostics name unreadable paths or the error).
        Otherwise stderr is discarded and lines are counted. Kept stderr is
        drained on its own pipe, so it never uses up the ``fetch_limit``."""
        args = shlex.split(" ".join(argv))
        cwd, refusal = self._rg_spawn_cwd(args)
        if refusal:
            return ExecuteResult(exit_code=126, cwd_error=refusal)
        try:
            proc = subprocess.Popen(
                args, cwd=cwd, env=_make_run_env(self.shell.env.env), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE if merge_stderr else subprocess.DEVNULL,
                # detached-spawn: ok — awaited rg under a deadline; the group is killed on timeout or interrupt
                start_new_session=True)
        except OSError:
            return ExecuteResult(exit_code=126)
        # Record the group at spawn, as LocalEnvironment._run_bash does: rg can exit between the
        # poll and the kill below, and on macOS a not-yet-reaped child has no pgid any more. It is
        # rg's pid by construction (start_new_session), never a getpgid read-back that same race loses.
        proc._hermes_pgid = proc.pid  # ty: ignore[missing-attribute]  # dynamic pgid metadata read by _kill_process_group_posix
        proc._hermes_pgid_start = get_process_start_time(proc.pid)  # ty: ignore[missing-attribute]  # dynamic pgid start time read by _kill_process_group_posix

        # Drain on a thread so a silent rg (huge tree, no hits yet) cannot pin the
        # caller past the deadline or past a /stop; the waiter below owns both.
        stdout_pipe = proc.stdout
        if stdout_pipe is None:
            _kill_process_group_posix(proc)
            proc.wait(timeout=5)
            return ExecuteResult(exit_code=126)
        chunks: list[bytes] = []
        ends = (b"\0",) if nul else (b"\0", b"\n") if merge_stderr else (b"\n",)  # names, rows, lines
        bounded, overflow = threading.Event(), threading.Event()
        drainer = threading.Thread(  # health: allow HX012 -- pipe drainer, reads no profile-scoped state
            target=_drain_records, args=(stdout_pipe, ends, fetch_limit, chunks, bounded, overflow),
            daemon=True)
        drainer.start()
        err_chunks: list[bytes] = []
        err_omitted = [0]
        err_drainer = None
        if merge_stderr:
            err_pipe = proc.stderr
            err_drainer = threading.Thread(  # health: allow HX012 -- pipe drainer, reads no profile-scoped state
                target=_drain_stderr_capped, args=(err_pipe, err_chunks, err_omitted), daemon=True)
            err_drainer.start()
        deadline = time.monotonic() + timeout
        exit_code: Optional[int] = None
        while True:
            drainer.join(0.05)
            if not drainer.is_alive() or bounded.is_set():
                break
            if tool_interrupt.is_interrupted():
                exit_code = 130
                break
            if time.monotonic() > deadline:
                exit_code = 124
                break
        if proc.poll() is None:  # native lane is POSIX-only (gate above)
            if exit_code == 124:  # the rest of the last second is for the row checks
                _kill_process_group_posix(proc, term_grace_s=_TERM_SECONDS)
            else:
                _kill_process_group_posix(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        drainer.join()
        stdout_pipe.close()
        stdout = b"".join(chunks).decode("utf-8", errors="replace")
        if err_drainer is not None:
            err_drainer.join()
            if proc.stderr is not None:
                proc.stderr.close()
            err_text = b"".join(err_chunks).decode("utf-8", errors="replace")
            if err_omitted[0]:
                err_text = err_text.rstrip("\n") + "\n" + _omitted_diagnostics_line(err_omitted[0]) + "\n"
            if nul:
                stdout = stdout[:stdout.rfind("\0") + 1]  # a cut-off last name would join the fence
            stdout = f"\0{stdout}\0\0{err_text}"
        if exit_code == 124:
            return ExecuteResult(stdout=stdout + f"\n[Command timed out after {timeout:.0f}s]", exit_code=124)
        if exit_code == 130:
            return ExecuteResult(stdout=stdout + "\n[Command interrupted]", exit_code=130)
        # A killed-at-bound rg reports a signal (negative returncode); head would have
        # left the pipeline at 0 unless rg itself already failed.
        if overflow.is_set():
            return ExecuteResult(stdout=stdout, exit_code=141)
        return ExecuteResult(stdout=stdout, exit_code=0 if bounded.is_set() else proc.returncode)

    def _run_rg_rows(self, words: list[str], fetch_limit: int, timeout: float, *,
                     nul: bool = False, cd: Optional[str] = None) -> _Rows:
        """Run an rg search and keep its first ``fetch_limit`` records with its stderr apart
        (``nul``: the records are NUL-terminated names). ``cd`` runs it in that directory,
        which only the shell transport can express."""
        if cd is None and self.shell.native_read_enabled():
            result = self._run_rg_native(words, fetch_limit, timeout, merge_stderr=True, nul=nul)
        else:
            enter = f"cd {self.shell.quote(cd)} && " if cd is not None else ""
            result = run_command(
                self.shell, _rows_command(f"{enter}{' '.join(words)} | {_head_records(fetch_limit, nul)}"), timeout)
        return _read_rows(result, tool="rg")

    @staticmethod
    def _names_by_path(rg_names: Callable[[str, int, float], _Rows], fetch: int, timeout: float,
                       call: SearchCall) -> _Rows:
        """The first ``fetch`` names of ``rg_names(sort, most, seconds)`` in path order. rg's threads print in
        another order each time, and pages cut from that lose and repeat names. Its own sort walks with one
        thread, slow where matches are rare: only for a list too long to sort here."""
        most = max(fetch, _SORTED_HERE)
        rows = rg_names("sort=none", most, timeout)
        names = _split_names(rows.text)
        if not rows.limit_reason and (len(names) >= most or rows.exit_code == 141):
            if not call.too_late():
                return rg_names("sort=path", fetch, engine_seconds(call.deadline, _SEARCH_SECONDS))
            rows = rows._replace(exit_code=124, limit_reason="search_timeout")
        return rows._replace(text="".join(f"{name}\0" for name in sorted(names, key=_path_order)[:fetch]))

    def _rg_hint_counts(self, words: list[str], limit: int, timeout: int,
                        call: Optional[SearchCall] = None) -> tuple[dict[str, int], int]:
        """``({path: count}, exit code)`` of an rg count run: the first ``limit`` files the read rules allow.
        Refused files are dropped before the cut, and a longer list is read when they took places in it,
        so a match in a refused file does not decide which allowed files are kept. It ends after ``timeout``
        seconds, or by the deadline of the ``call`` it belongs to."""
        call = call or SearchCall()
        if call.too_late():
            return {}, 124
        rg, *args = words
        words = [rg, *_RG_ROW_FLAGS, *args]
        fetch, deadline = limit, min(time.monotonic() + timeout, call.deadline)
        while True:
            rows = self._run_rg_rows(words, fetch, engine_seconds(deadline, timeout))
            if rows.error:
                return {}, 2
            records, unreadable = _split_rows(rows.text)  # no root: a count run prints no notices
            readable, checked = _allowed_before(deadline, records, call, lambda path: self.read_refused(path, call.rules))
            allowed = [(path, int(n)) for path, n in readable if n.isdigit()]
            if checked and (len(allowed) >= limit or len(records) + unreadable < fetch):
                return dict(allowed[:limit]), rows.exit_code
            if not checked or time.monotonic() >= deadline:
                return dict(allowed[:limit]), 124
            fetch *= 4

    def _quote_executable(self, executable: str) -> str:
        """Quote an executable without leaking controller path semantics."""
        if re.fullmatch(r"[A-Za-z0-9_.-]+", executable):
            return executable
        if self.shell.host_fs:
            return self.shell.quote_native(executable)
        return "'" + executable.replace("'", "'\"'\"'") + "'"

    @staticmethod
    def _unquoted(word: str) -> str:
        """A shell-quoted path as the engine receives it."""
        return shlex.split(word)[0]

    # --- macOS protected-folder exclusions --------------------------------------

    def _macos_search_exclusions(self, path: str) -> list[str]:
        """Protected descendants to prune for this search root, if any. Gated on
        ``env.is_local``: ``sys.platform``/``_HOME`` describe the CONTROLLER, but the
        search runs on ``env``'s host. Envs without the flag default to local
        semantics; pruning is a warning-carrying skip, never data loss."""
        env = self.shell.env
        if env is not None and getattr(env, "is_local", True) is False:
            return []
        cwd = self.shell.cwd
        return _macos_protected_search_exclusions(path, cwd=cwd, home=_HOME, platform=sys.platform)

    def _protected_prune_paths(self, path: str) -> list[str]:
        """Absolute-ish protected paths for find's ``-path ... -prune``."""
        return [os.path.normpath(os.path.join(path, item)) for item in self._macos_search_exclusions(path)]

    def _effective_macos_search_exclusions(self, roots: list[str]) -> list[tuple[str, str, str]]:
        """Unique ``(root, relative, absolute)`` exclusions across ``roots``, never
        pruning a root the caller chose explicitly."""
        cwd = self.shell.cwd
        use_posix_paths = _posix_roots(roots)

        def normalized(root: str) -> str:
            if use_posix_paths:
                return posixpath.normpath(root if posixpath.isabs(root) else posixpath.join(cwd, root))
            return os.path.normcase(os.path.abspath(os.path.normpath(root)))

        normalized_roots = [normalized(root) for root in roots]
        explicit_roots = set(normalized_roots)
        seen = set()
        effective = []
        for root, normalized_root in zip(roots, normalized_roots):
            for relative in self._macos_search_exclusions(root):
                if use_posix_paths:
                    absolute = key = posixpath.normpath(posixpath.join(normalized_root, relative))
                else:
                    absolute = os.path.normpath(os.path.join(root, relative))
                    key = os.path.normcase(os.path.abspath(absolute))
                if key in explicit_roots or key in seen:
                    continue
                seen.add(key)
                effective.append((root, relative, absolute))
        return effective

    @staticmethod
    def _macos_protected_search_warning(paths: list[str]) -> str:
        skipped = ", ".join(os.path.basename(item) for item in paths)
        return ("Skipped macOS protected folders during broad search to avoid "
                f"an unattended privacy prompt: {skipped}. Search a protected "
                "folder directly when access is intentional.")

    @staticmethod
    def _hidden_prune_expr(q_roots: list[str]) -> str:
        """find clause pruning hidden dirs while keeping an explicitly selected dot-named root
        (dir or single file) — find echoes each start point as given, so ``! -path`` matches it."""
        exemptions = "".join(f" ! -path {root}" for root in q_roots)
        return f"\\( -type d -name '.*'{exemptions} \\) -prune"

    def _prune_expr(self, protected_paths: list[str]) -> str:
        """find ``\\( -path A -o -path B \\) -prune`` clause for the protected dirs."""
        terms = " -o ".join(f"-path {self.shell.quote(item)}" for item in protected_paths)
        return f"\\( {terms} \\) -prune"

    def _root_under_hidden_dir(self, path: str) -> bool:
        """True when the search root or any ancestor is dot-named (``~/.hermes/skills``)."""
        root = _normalized_filename_search_root(self.shell.env, path or ".", self.shell.cwd)
        return any(part.startswith(".") and part not in (".", "..") for part in root.replace("\\", "/").split("/"))

    def _rg_exclusion_globs(self, path: str) -> list[str]:
        """``--glob '!<dir>/**'`` pairs excluding protected dirs from an rg run."""
        out: list[str] = []
        for item in self._macos_search_exclusions(path):
            out.extend(["--glob", self.shell.quote(f"!{item}/**")])
        return out

    def _refused_below(self, root: str, call: SearchCall) -> Optional[list[str]]:
        """``refused_below``, or nothing for a caller that brings no read rules."""
        return call.below(self.shell, root) if call.refused else []

    def _path_exists_probe(self, path: str) -> ExecuteResult:
        """Existence probe; stdout contains "exists" or "not_found" (or the probe's
        ``cwd_error`` when the exec wrapper itself failed)."""
        if self.shell.native_read_enabled():
            if os.path.isabs(path):
                return ExecuteResult(stdout="exists" if os.path.exists(path) else "not_found")
            cwd, usable = self.shell.session_cwd_usable()
            if not usable:
                # The shell transport reports this through ``_exec``; without it "." reads as
                # "Path not found" and the model goes looking for a path that was never the fault.
                return ExecuteResult(exit_code=126, cwd_error=_missing_session_cwd_error(cwd, path))
            return ExecuteResult(stdout="exists" if os.path.exists(os.path.join(cwd, path)) else "not_found")
        return self.shell.run(f"test -e {self.shell.quote(path)} && echo exists || echo not_found")

    def _dispatch_search(self, pattern: str, path: str, target: str,
                         file_glob: Optional[str], limit: int, offset: int,
                         output_mode: str, context: int, order: str = "discovery",
                         call: Optional[SearchCall] = None) -> SearchResult:
        if target == "files":
            return self._search_files(pattern, path, limit, offset, order, call)
        return self._search_content(pattern, path, file_glob, limit, offset, output_mode, context, call)

    def whole_names(self, folder: str, refused: Callable[[str], bool], cwd: Optional[str] = None) -> list[str]:
        """Names in ``folder`` for a "not found" hint: no dotfiles, and none holding a line break, which would
        read as several. The caller still has to ask ``refused`` (``read_check``) about each one it shows. A
        refused folder is not listed: a link in it may point at a file that can be read."""
        if refused(folder):
            return []
        if self.shell.native_read_enabled():
            try:
                entries = sorted(map(os.fsencode, os.listdir(self.shell.native_path(folder))))
            except OSError:
                return []
            # Undecodable bytes become U+FFFD, as on the shell transport: such a name is refused.
            names = [entry.decode("utf-8", "replace") for entry in entries if not entry.startswith(b".")]
        else:
            root = self.shell.quote(find_operand(folder))
            # 127: this backend has no ``find``, so its shell lists the folder itself.
            listing = _read_rows(self.shell.run(_rows_command(
                f"{{ find -H {root} -mindepth 1 -maxdepth 1 ! -name '.*' -print0; [ $? -ne 127 ] || "
                f"for f in {root}/*; do if [ -e \"$f\" ] || [ -L \"$f\" ]; then printf '%s\\000' \"$f\"; fi; done; }}"
                f" | {_SWAP_NUL_NEWLINE} | LC_ALL=C sort | {_SWAP_NUL_NEWLINE}"), cwd=cwd))
            names = list(map(posixpath.basename, _split_names(listing.text)))
        return [name for name in names if name.splitlines() == [name] and not name.startswith(".")]  # dotglob

    def _path_not_found_result(self, path: str) -> SearchResult:
        """Error result for a missing search root, with nearby-entry suggestions."""
        parent = os.path.dirname(path) or "."
        basename_query = os.path.basename(path)
        hint_parts = [f"Path not found: {path}"]
        lookup_cwd = self.shell.lookup_cwd()  # a missing absolute root: its parent listing needs no session directory
        parent_check = self.shell.run(f"test -d {self.shell.quote(parent)} && echo yes || echo no", cwd=lookup_cwd)
        if "yes" in parent_check.stdout and basename_query:
            lq = basename_query.lower()
            refused = self.read_check()
            # Refused names go before the cut: one that took a place in it would show by the name it pushed out.
            allowed = (e for e in self.whole_names(parent, refused, cwd=lookup_cwd) if not refused(os.path.join(parent, e)))
            candidates = [
                os.path.join(parent, e) for e in itertools.islice(allowed, 20)
                if lq in e.lower() or e.lower() in lq or e.lower().startswith(lq[:3])]
            if shown := self.first_allowed(candidates):
                hint_parts.append("Similar paths: " + ", ".join(shown))
        return SearchResult(error=". ".join(hint_parts), total_count=0)

    def _try_multi_path_search(self, pattern: str, path: str, target: str,
                               file_glob: Optional[str], limit: int, offset: int,
                               output_mode: str, context: int, order: str, call: SearchCall,
                               root_of: Callable[[str], str]) -> Optional[SearchResult]:
        """Recover a not-found ``path`` that is really several paths in one string.
        Commas explicitly delimit paths (internal spaces preserved); without commas
        split on whitespace. Search every existing part, merge, and note skipped
        parts. None when it doesn't look like a multi-path string. ``path`` is as the model wrote it: a blank in
        the folder or home it resolves to separates nothing."""
        if "," in path:
            parts = [part.strip() for part in path.split(",") if part.strip()]
        else:
            parts = path.split()
        if len(parts) < 2:
            return None
        placed = [p for p in parts if self.shell.cwd_known or p.startswith("/")]
        existing, missing, unresolved, refused = [], [], [], []
        for p in placed:
            try:
                expanded = self.shell.expand_path(root_of(p))
            except PermissionError:
                refused.append(p)
                continue
            except ValueError:  # a home the backend does not know
                missing.append(p)
                continue
            if self._refused_below(expanded, call) is None:  # also when it is not there: the note must not tell which
                refused.append(p)
                continue
            probe = self._path_exists_probe(expanded)
            # With the session directory gone a part that needs it is not "missing": it was never looked up.
            (unresolved if probe.cwd_error else existing if "exists" in probe.stdout else missing).append(expanded)
        if not existing and not refused:
            return None
        if not existing:  # never a "not found" reply: its look at the names there would tell
            return SearchResult(error=f"Nothing was searched in {path}: the read rules refuse {named_files(refused)}")
        if len(placed) < len(parts):
            return SearchResult(error=unknown_cwd_error(path))
        if target == "files":
            # One global traversal across roots so modified ordering and pagination
            # are exact; root admission wraps the actual rg/find invocation.
            merged = self._search_files(pattern, existing, limit, offset, order, call)
            children = [merged]
        else:
            merged, children = SearchResult(), []
            # A page of names is cut from the whole list, not from each root's own page.
            skip, most = (0, offset + limit) if output_mode == "files_only" else (offset, limit)
            for root in existing:
                sub = self._search_content(pattern, root, file_glob, most, skip, output_mode, context, call)
                if sub.error:
                    return sub
                self._add_hidden_note(sub, pattern, root, file_glob, call)
                children.append(sub)
                merged.matches.extend(sub.matches)
                merged.files.extend(sub.files)
                merged.counts.update(sub.counts)
                merged.total_count += sub.total_count
                merged.truncated = merged.truncated or sub.truncated
                merged.limit_reason = merged.limit_reason or sub.limit_reason
            merged.matches = merged.matches[:limit]
            names = list(dict.fromkeys(merged.files))  # a root can lie in another one
            merged.total_count -= len(merged.files) - len(names)
            merged.truncated = merged.truncated or len(names) > offset + limit
            merged.files = names[offset:offset + limit]
        note = f"path contained {len(parts)} entries; searched {len(existing)} that exist"
        if missing:
            note += "; skipped missing: " + ", ".join(missing[:3])
            if len(missing) > 3:
                note += f" (+{len(missing) - 3} more)"
        if unresolved:
            note += ("; not looked up, the session's working directory no longer exists: "
                     + ", ".join(unresolved[:3]))
        if refused:
            note += "; not searched, the read rules refuse: " + named_files(refused)
        has_results = bool(merged.total_count or merged.matches or merged.files or merged.counts)
        warning_parts = [*_merge_child_warnings(children, has_results), note]
        if not merged.error:
            protected_paths = [absolute for _r, _rel, absolute in self._effective_macos_search_exclusions(existing)]
            if protected_paths:
                warning_parts.append(self._macos_protected_search_warning(protected_paths))
        merged.warning = " ".join(warning_parts)
        return merged

    def _search_prune_glob_args(self) -> str:
        """rg globs pruning known heavyweight recursive subtrees. Both forms are
        needed: globs are relative to each rg root, so ``**/name/**`` alone misses an
        explicitly selected ``name/`` root. Names come from the shared scan policy —
        no second search-only list."""
        globs = []
        for dirname in sorted(SEARCH_PRUNE_DIR_NAMES):
            for prefix in ("", "**/"):
                globs.extend(("--glob", self.shell.quote(f"!{prefix}{dirname}/**")))
        return " ".join(globs)

    # (rg flags, message template) probes for a 0-match content search, in order.
    # The fixed-string probe only runs when the pattern has regex metacharacters.
    _ZERO_MATCH_PROBES = (
        ("-i", "0 exact matches, but case-insensitive matches exist in: {paths} — the pattern's casing may be wrong."),
        # rg skips dotdirs and .gitignore'd files by default; say so instead of a bare zero.
        ("--hidden --no-ignore", "0 matches in visible files, but hidden or gitignored files "
                                 "match: {paths} — these are excluded by default."),
        ("-F", "0 regex matches, but literal matches exist in: {paths} — the "
               "pattern contains regex metacharacters that likely need escaping "
               "(or pass a simpler substring)."),
    )

    def _zero_match_probe(self, pattern: str, path: str, file_glob: Optional[str],
                          call: Optional[SearchCall] = None) -> Optional[str]:
        """Steering hint for a 0-match content search, or None: a bare zero gives the
        model nothing to act on, so run cheap count-only rg probes (case-insensitive,
        hidden/ignored, fixed-string) and report the first that hits."""
        rg_executable = self.shell.resolve_command('rg')
        if not rg_executable:
            return None
        rg = self._quote_executable(rg_executable)
        has_meta = bool(re.search(r"[.\[\](){}?*+^$\\|]", pattern))
        call = call or SearchCall()
        glob_expr = self._hint_globs(path, file_glob, call)
        if glob_expr is None:
            return None
        for flags, template in self._ZERO_MATCH_PROBES:
            if flags == "-F" and not has_meta:
                continue
            # The hidden/ignored probe keeps --no-ignore so project-local ignored
            # files stay diagnosable, but prunes heavyweight trees before rg recurses.
            if flags.startswith("--hidden"):
                glob_expr_probe = f"{glob_expr} {self._search_prune_glob_args()}"
            else:
                glob_expr_probe = glob_expr
            # --with-filename: for a single file rg prints a bare count, with no path to check.
            probe_words = [rg, flags, "--count-matches", "--with-filename", glob_expr_probe,
                           "-e", self.shell.quote(pattern, translate_path=False), "--", self.shell.quote_native(path)]
            counts, _code = self._rg_hint_counts(probe_words, 50, timeout=30, call=call)
            if counts:
                return template.format(paths=named_files(sorted(counts), number=False))
        return None

    def _hint_globs(self, path: str, file_glob: Optional[str], call: SearchCall) -> Optional[str]:
        """The caller's ``file_glob`` and what keeps a hint probe out of the refused places below ``path``;
        None when ``path`` itself is refused."""
        skip = call.below(self.shell, path)
        if skip is None:
            return None
        args = rg_refused_args(self.shell, {self._unquoted(self.shell.quote_native(path)): skip}, file_glob)
        return " ".join([f" --glob {self.shell.quote(file_glob)}" if file_glob else "", *args])

    def read_refused(self, path: str, rules: Optional[ReadRules] = None) -> bool:
        """Whether the read rules refuse ``path`` (as the search backend names it), now. A hint must
        not name or count such a file: that would confirm guesses about its content. ``path`` is
        not normalised first: ``link/../auth.json`` sits beside the link's target, not the link.
        A name that is not valid UTF-8 arrives with U+FFFD in it, so the real path cannot be checked."""
        try:
            return "\ufffd" in path or any(get_read_block_error(p, rules) for p in self.shell.judged_paths(path))
        except RuntimeError:  # a link loop, on Python before 3.13
            return True

    def read_check(self) -> Callable[[str], bool]:
        """``read_refused`` for a caller that ranks many names: the refused locations are looked up once, here,
        so the answer goes stale. Ask ``read_refused`` again before a file is opened or a name is shown."""
        return functools.partial(self.read_refused, rules=read_rules())

    def first_allowed(self, paths: list[str]) -> list[str]:
        """The first five of ``paths`` the read rules allow now: the names a hint shows."""
        return list(itertools.islice(itertools.filterfalse(self.read_refused, paths), 5))

    def may_open(self, path: str) -> bool:
        """Whether to open ``path``, a look-alike of the name that was typed: it is there, it is no link, and the
        read rules allow it. A link can lead to a refused file only while it is opened, too briefly for any check
        to see. A profile is known by its folder, so a file is looked for before and after the rules are asked."""
        if not self.shell.host_fs:
            # The answer is a word: a backend that fails can give any exit code, and then the path counts as a link.
            asked = f"if [ -L {self.shell.quote(path)} ]; then echo link; else echo plain; fi"
            return not self.read_refused(path) and self.shell.run(asked).stdout.split()[-1:] == ["plain"]
        native = self.shell.native_path(path)

        def plain() -> bool:
            return os.path.exists(native) and not os.path.islink(native)

        return plain() and not self.read_refused(path) and plain()

    def _holds_user_home(self, path: str) -> bool:
        """Whether ``path`` is, or holds, a home of the backend's user: locally the one a terminal
        command gets now (a session's own ``export HOME`` included), and every other one a home mode
        can give it (real or profile home)."""
        if self.shell.host_fs:
            home = _effective_local_run_env(self.shell.env).get("HOME")  # no str when exported empty
            homes = (None, home if isinstance(home, str) and home else None, *_guard_homes())
            return any(self._is_broad_local_search_root(path, h) for h in homes)
        if self._remote_home is None:
            self._remote_home = posixpath.normpath(self.shell.expand_path("~"))
        home, root = self._remote_home, _normalized_filename_search_root(self.shell.env, path, self.shell.cwd)
        return not posixpath.isabs(home) or home == root or home.startswith(root.rstrip("/") + "/")

    def hidden_match_counts(self, pattern: str, path: str, file_glob: Optional[str],
                            shown: Collection[str] = (), timeout: int = 30,
                            call: Optional[SearchCall] = None) -> Optional[dict[str, int]]:
        """Matching-line count per file that the default skip of hidden and gitignored files left out of
        ``shown`` (heavyweight trees still pruned), from bounded count-only rg runs; None without rg, past
        the bound, or at a home folder. Files the read rules refuse are left out without a trace.
        A complete result reports it to say whether the default skip hid anything, the question
        models otherwise answer by re-running the search with grep."""
        rg_executable = self.shell.resolve_command('rg')
        path = self.shell.expand_path(path)  # the same backend root the primary search used (~ included)
        if not rg_executable or self._holds_user_home(path):
            return None
        call = call or SearchCall()
        glob_expr = self._hint_globs(path, file_glob, call)
        if glob_expr is None:
            return None

        def matching(flags: str) -> Optional[dict[str, int]]:
            words = [self._quote_executable(rg_executable), flags, "--count --with-filename",
                     f"{glob_expr} {self._search_prune_glob_args()}",
                     "-e", self.shell.quote(pattern, translate_path=False), "--", self.shell.quote_native(path)]
            counts, code = self._rg_hint_counts(words, _HIDDEN_MATCH_BOUND, timeout, call)
            return counts if code in (0, 1) and len(counts) < _HIDDEN_MATCH_BOUND else None

        everywhere = matching("--hidden --no-ignore")
        if everywhere is None:
            return None
        left_out = {p: n for p, n in everywhere.items() if p not in shown}
        if left_out and shown:
            # A cut answer shows only some files, and paths parsed out of match lines can differ from
            # rg's own (``x:12:y.py``): ask rg which files are visible.
            visible = matching("")
            if visible is None:
                return None
            left_out = {p: n for p, n in left_out.items() if p not in visible}
        return left_out

    def _add_hidden_note(self, result: SearchResult, pattern: str, path: str, file_glob: Optional[str],
                         call: SearchCall) -> None:
        """Name the hidden or gitignored matching files on an answer that gets no ``complete`` line
        (cut, a later page, or one of several folders). Zero-match answers have their own hint."""
        if (result.error or result.limit_reason or not result.total_count
                or _heavy_filename_root(self.shell.env, [path], self.shell.cwd)):
            return
        shown = {m.path for m in result.matches} | set(result.files) | set(result.counts)
        try:
            left_out = self.hidden_match_counts(pattern, path, file_glob, shown=shown or {""}, timeout=2, call=call)
        except Exception:  # health: allow BLE001 -- advisory hint probe must never fail a completed search
            return
        if left_out:
            note = ("Incomplete: more files match but are hidden or gitignored, so they are excluded by default: "
                    f"{named_files(sorted(left_out), number=False)}. "
                    "Search such a file by its own path to see its matches.")
            result.warning = f"{result.warning} {note}" if result.warning else note

    def _is_broad_local_search_root(self, path: str, home: Optional[str] = None) -> bool:
        """Whether a no-rg LOCAL root (filesystem root, $HOME or an ancestor of it) is
        unsafe for recursive find. ``home``: check that home instead of $HOME.
        Controller paths never classify remotes."""

        if not self.shell.host_fs:
            return False

        def normalized(value: str) -> str:
            if _IS_WINDOWS:
                value = _msys_to_windows_path(value).replace("\\", "/")
            if not os.path.isabs(value):
                value = os.path.join(self.shell.cwd, value)
            # Classify the linked target, not the link: ``find -H`` now follows an
            # operand symlink, so a link pointing at $HOME (or at the filesystem root)
            # must not slip a recursive find past this guard (#116270). Local-only by
            # the isinstance check above, so this resolves on the host that runs find.
            return os.path.normcase(os.path.realpath(value))

        root = normalized(path)
        home = normalized(home or _HOME)
        drive = os.path.splitdrive(root)[0]
        anchor = drive + os.sep if drive else os.path.abspath(os.sep)
        if root == os.path.normcase(anchor):
            return True
        try:
            common = os.path.commonpath([root, home])
        except ValueError:
            return False
        return root == home or common == root

    def _filter_hidden_descendants(self, paths: list[str], root: Path) -> list[str]:
        """Drop hidden descendants while allowing an explicit hidden search root."""
        normalized_root = root.resolve()
        filtered = []
        for item_path in paths:
            try:
                rel_parts = Path(item_path).resolve().relative_to(normalized_root).parts
            except ValueError:
                rel_parts = Path(item_path).parts
            if any(part not in {".", ".."} and part.startswith(".") for part in rel_parts):
                continue
            filtered.append(item_path)
        return filtered

    def _filter_gitignored_paths(self, paths: list[str], root: str, call: SearchCall) -> list[str]:
        """Drop paths ignored by git when *root* is inside a git worktree.

        ``-c core.fsmonitor=false`` is a security override, not a preference: git runs
        the program named by the searched repo's own ``core.fsmonitor`` config, and a
        command-line ``-c`` outranks the repo config (#137582)."""
        if not paths:
            return paths

        escaped_root = self.shell.quote(root)
        lookup_cwd = self.shell.lookup_cwd()  # ``git -C <root>``: the answer does not depend on the session directory
        probe = self.shell.run(
            f"git -c core.fsmonitor=false -C {escaped_root} rev-parse --is-inside-work-tree >/dev/null 2>&1",
            cwd=lookup_cwd, timeout=call.seconds(10),
        )
        if probe.exit_code != 0:
            return paths

        result = self.shell.run(
            f"{_SWAP_NUL_NEWLINE} | git -c core.fsmonitor=false -C {escaped_root} check-ignore -z --stdin"
            f" | {_SWAP_NUL_NEWLINE}",
            cwd=lookup_cwd, timeout=call.seconds(10),
            stdin_data=_swapped_names(paths),
        )
        ignored = {name.replace("\0", "\n") for name in result.stdout.split("\n")}
        return [item_path for item_path in paths if item_path not in ignored]

    def _sort_paths_by_mtime(self, paths: list[str], call: SearchCall) -> tuple[list[str], Optional[str]]:
        """``(paths newest-first by the backend's metadata, "search_timeout" if the time ran out on the way)``.
        The loop ends itself just before the deadline: a command that has to be killed runs past it."""
        if len(paths) < 2:
            return paths, None
        if not (seconds := call.seconds(60) - 1):
            return paths, "search_timeout"
        script = (
            f"__end=$((SECONDS + {seconds})); {_SWAP_NUL_NEWLINE} | "
            "while [ $SECONDS -lt $__end ] && { IFS= read -r -d '' item || [ -n \"$item\" ]; }; do "
            'mtime="$(stat -c%Y -- "$item" 2>/dev/null '
            '|| stat -f%m -- "$item" 2>/dev/null || true)"; '
            "printf '%s\\n' \"${mtime:-0}\"; "
            "done"
        )
        result = self.shell.run(script, cwd=self.shell.lookup_cwd(), timeout=call.seconds(60),
                                stdin_data=_swapped_names(paths))

        mtimes = []
        for line in result.stdout.splitlines()[:len(paths)]:
            try:
                mtimes.append(float(line))
            except ValueError:
                mtimes.append(0.0)
        # A path can disappear between traversal and stat, or its turn never come. Keep such
        # paths at the end, preserving their existing relative order as a stable fallback.
        limit_reason = "search_timeout" if len(mtimes) < len(paths) or result.exit_code == 124 else None
        mtimes.extend([0.0] * (len(paths) - len(mtimes)))
        ranked = sorted(zip(mtimes, paths), key=lambda pair: pair[0], reverse=True)
        return [item for _, item in ranked], limit_reason

    def _in_order(self, paths: list[str], order: str, call: SearchCall) -> tuple[list[str], Optional[str]]:
        return self._sort_paths_by_mtime(paths, call) if order == "modified" else (sorted(paths, key=_path_order), None)

    def _search_directories_with_find(
        self, pattern: str, path: str, fetch_limit: int, call: SearchCall, order: str
    ) -> tuple[list[str], Optional[str]]:
        """Return matching descendant directories using find, if available.

        ``rg --files`` and ``find -type f`` both enumerate files only, so
        directories — especially empty ones — are invisible (#54347). rg stays
        authoritative for which *files* survive ignore processing; this adds
        the matching directory entries so the tool honours its documented
        ls-replacement contract.
        """
        lookup_cwd = self.shell.lookup_cwd()
        if lookup_cwd and not os.path.isabs(path):
            return [], None  # the session directory vanished after rg ran: never ``find .`` from "/"
        # A live session keeps the plain lookup; only a deleted directory needs it run from "/".
        has_find = self.shell.has_command("find", cwd=lookup_cwd) if lookup_cwd else self.shell.has_command("find")
        if fetch_limit <= 0 or not has_find:
            return [], None

        operand = find_operand(path)
        escaped_path = self.shell.quote(operand)
        escaped_pattern = self.shell.quote(pattern)
        q_roots = [escaped_path]
        hidden_prune = self._hidden_prune_expr(q_roots)
        if skip := self._refused_below(path, call):
            hidden_prune = f"{find_refused_prune(self.shell, {operand: skip})} -o {hidden_prune}"
        base = f"find -H {escaped_path} -mindepth 1 {hidden_prune} -o -type d ! -name '.*' -name {escaped_pattern}"

        def find(output: str) -> tuple[ExecuteResult, _Rows]:
            result = run_command(self.shell, _rows_command(f"{base} {output}"),
                                 min(30, engine_seconds(call.deadline, 30)), cwd=lookup_cwd)
            return result, _read_rows(result)

        result, rows = find(f"-printf '%T@ %p\\0' | {_SWAP_NUL_NEWLINE} | sort -rn | {_SWAP_NUL_NEWLINE}")
        if result.cwd_error:  # find never ran: the wrapper's message is not a list of directories
            return [], None
        dirs, limit_reason = [name.partition(" ")[2] for name in _split_names(rows.text)], rows.limit_reason

        if not dirs and not limit_reason:
            # Try without -printf (BSD find compatibility -- macOS)
            rows = find("-print0")[1]
            dirs, limit_reason = _split_names(rows.text), rows.limit_reason
        if operand != path:  # rg names the files without the ``./``
            dirs = [name.removeprefix("./") for name in dirs]

        if dirs:
            # An explicitly selected hidden root keeps its (hidden) subtree;
            # any other hidden descendants stay invisible, matching rg.
            if self._root_under_hidden_dir(path):
                dirs = self._filter_hidden_descendants(dirs, Path(path))
            dirs = self._filter_gitignored_paths(dirs, path, call)
        # Checked before they are sorted: a sort that uses up the time then costs the order, not the folders.
        allowed, checked = _allowed_before(call.deadline, [(name, "") for name in dirs], call, call.refuses)
        dirs, sort_reason = self._in_order([name for name, _ in allowed], order, call)
        return dirs[:fetch_limit], limit_reason or (sort_reason if checked else "search_timeout")

    @staticmethod
    def _admitted(keys: tuple[tuple[str, str, str], ...], call: SearchCall) -> bool:
        """``_acquire_filename_search_roots``. The wait for another search is not part of this one's time."""
        asked = time.monotonic()
        admitted = _acquire_filename_search_roots(keys)
        call.deadline += time.monotonic() - asked
        return admitted

    def _search_files(self, pattern: str, path: str | list[str], limit: int, offset: int,
                      order: str = "discovery", call: Optional[SearchCall] = None) -> SearchResult:
        """Search for files by name (glob-like) across one or more roots: rg --files,
        else a bounded find. ``order``: "discovery" (fast, bounded) or "modified"
        (exact global newest-first; needs rg 14+ or GNU find)."""
        call = call or SearchCall()
        search_pattern = pattern if (not pattern.startswith('**/') and '/' not in pattern) \
            else pattern.split('/')[-1]
        roots = [path] if isinstance(path, str) else path
        if not roots:
            return SearchResult(error="File search requires at least one search root in 'path'.")
        heavy = _heavy_filename_root(self.shell.env, roots, self.shell.cwd)
        if heavy:
            return SearchResult(error=_HEAVY_FILENAME_ROOT_REFUSAL.format(root=heavy))
        skip = {root: places for root in roots if (places := self._refused_below(root, call)) is not None}
        if not skip:
            return SearchResult()
        if len(skip) < len(roots):
            path = roots = list(skip)

        # Prefer ripgrep: bounded parallel traversal with ignore semantics. Resolve
        # the engine and exact-order capability BEFORE admission so a queued request
        # does not occupy a root while doing command discovery.
        if self.shell.has_command("rg"):
            rg_executable = self.shell.resolve_command("rg") or "rg"
            if order == "modified":
                capability_error = self._modified_rg_capability_error(rg_executable)
                if capability_error:
                    return SearchResult(error=capability_error)
            keys = _filename_search_root_keys(self.shell.env, roots, self.shell.cwd)
            if not self._admitted(keys, call):
                return SearchResult(error=_ADMISSION_INTERRUPTED_ERROR)
            try:
                return self._search_files_rg(search_pattern, path, limit, offset, order,
                                             rg_executable=rg_executable, call=call)
            finally:
                _release_filename_search_roots(keys)

        # A local find rooted at/above $HOME or a filesystem root can take minutes and
        # prompt on protected paths: refuse before invoking find.
        if any(self._is_broad_local_search_root(root) for root in roots):
            return SearchResult(error=(
                "Broad local file search without ripgrep is disabled because "
                "find cannot keep this traversal safely bounded. Install "
                "ripgrep or search a narrower directory."))
        if not self.shell.has_command("find"):
            return SearchResult(
                error="File search requires 'rg' (ripgrep) or 'find'. "
                      "Install ripgrep for best results: "
                      "https://github.com/BurntSushi/ripgrep#installation")

        # Prune hidden descendant dirs (and hidden files, matching rg's default) while
        # still allowing an explicitly selected hidden root; roots like ``-x`` and ``(`` get
        # ``./`` so find doesn't parse them as options.
        find_roots = list(map(find_operand, roots))
        q_roots = [self.shell.quote(root) for root in find_roots]
        hidden_prune = f" {self._hidden_prune_expr(q_roots)} -o"
        protected_paths = [absolute for _r, _rel, absolute in self._effective_macos_search_exclusions(roots)]
        protected_prune = f" {self._prune_expr(protected_paths)} -o" if protected_paths else ""
        if call.refused:
            in_find = {root: skip[given] for root, given in zip(find_roots, roots)}
            protected_prune += f" {find_refused_prune(self.shell, in_find)} -o"
        fetch_limit = offset + limit + 1
        # ``-H`` follows a symlink handed in as an OPERAND, and only an operand: without
        # it ``find <link> -type f`` tests the link itself, so ``target="files"`` listed
        # nothing at all for a symlinked root - total_count: 0, no error, no warning,
        # indistinguishable from an empty directory - while ``rg --files`` followed the
        # same argument (#116270). Following the operand inside the command is also what
        # covers a link that only exists on the execution host (SSH/container), with no
        # probe of its own. That contract forbids ``-mindepth 1`` here: with ``-H`` the
        # followed operand IS depth 0, so it would exclude the root itself — the only
        # match when the root is a symlink to a file. The root directory itself is
        # excluded by path identity instead, inside the ``-type d`` arm (the ``-type f``
        # arm must keep the depth-0 match). ``-path`` matching is literal against the
        # path as find echoes it, which is the operand verbatim, so the operand needs
        # its glob metacharacters escaped.
        root_exemptions = "".join(
            f" ! -path {self.shell.quote(root)}"
            for root in _find_literal_path_expressions(find_roots)
        )
        base = (f"find -H {' '.join(q_roots)}{protected_prune}{hidden_prune} "
                f"\\( -type f -o \\( -type d{root_exemptions} \\) \\) "
                f"! -name '.*' -name {self.shell.quote(search_pattern)}")

        def run(fetch: int, timeout: float) -> _Rows:
            # Names travel NUL-terminated, swapped to lines for sort and head.
            if order == "modified":
                cmd = (f"{base} -printf '%T@ %p\\0' | {_SWAP_NUL_NEWLINE} | sort -rn | "
                       f"head -n {fetch} | {_SWAP_NUL_NEWLINE}")
            else:
                cmd = f"{base} -print0 | {_head_records(fetch, True)}"
            return _read_rows(run_command(self.shell, _rows_command(cmd), timeout))

        def split(text: str) -> tuple[list[tuple[str, str]], int]:
            names = _split_names(text)
            if order == "modified":
                names = [name.partition(" ")[2] for name in names]
            if _IS_WINDOWS and self.shell.host_fs:
                names = [_msys_to_windows_path(name) for name in names]
            return [(name, "") for name in names], 0

        keys = _filename_search_root_keys(self.shell.env, roots, self.shell.cwd)
        if not self._admitted(keys, call):
            return SearchResult(error=_ADMISSION_INTERRUPTED_ERROR)
        try:
            rows, records, _ = _read_allowed(run, split, fetch_limit, call)
        finally:
            _release_filename_search_roots(keys)
        if rows.error:
            return SearchResult(error=rows.error)
        limit_reason = rows.limit_reason
        diagnosed = _read_diagnostics(rows.diagnostics, [self._unquoted(root) for root in q_roots])
        raw_files = [name for name, _ in records]
        failure, partial_warning = _find_exit_verdict(rows.exit_code, raw_files, diagnosed,
                                                      fetch_limit, order)
        if failure is not None:
            return failure

        return SearchResult(
            files=raw_files[offset:offset + limit], total_count=len(raw_files),
            truncated=len(raw_files) > offset + limit or bool(limit_reason),
            limit_reason=limit_reason, warning=partial_warning, skipped_count=diagnosed.skipped)

    def _search_files_rg(self, pattern: str, path: str | list[str], limit: int, offset: int,
                         order: str = "discovery", rg_executable: Optional[str] = None,
                         call: Optional[SearchCall] = None) -> SearchResult:
        """File-name search via ``rg --files`` (respects .gitignore, skips hidden dirs,
        parallel walk). Discovery order is by path, bounded and fast; exact modification-time
        ordering is explicit because it scans globally."""
        call = call or SearchCall()
        # Wrap bare names so -g matches at any depth (equivalent to find -name).
        glob_pattern = f"*{pattern}" if ('/' not in pattern and not pattern.startswith('*')) else pattern
        roots = [path] if isinstance(path, str) else path
        fetch_limit = limit + offset + 1
        effective_exclusions = self._effective_macos_search_exclusions(roots)
        scoped_common = None
        command_roots = roots
        if len(roots) > 1 and effective_exclusions and _posix_roots(roots):
            # Several roots: rg globs are root-relative, so cd to the common ancestor
            # and express roots + exclusions relative to it.
            cwd = self.shell.cwd
            absolute_roots = [
                posixpath.normpath(root if posixpath.isabs(root) else posixpath.join(cwd, root))
                for root in roots]
            scoped_common = posixpath.commonpath(absolute_roots)
            command_roots = [posixpath.relpath(root, scoped_common) for root in absolute_roots]
            exclusion_terms = [
                f"--glob {self.shell.quote(f'!{posixpath.relpath(absolute, scoped_common)}/**')}"
                for _r, _rel, absolute in effective_exclusions]
        else:
            exclusion_terms = [
                f"--glob {self.shell.quote(f'!{relative}/**')}"
                for _r, relative, _abs in effective_exclusions]
        if call.refused:
            in_rg = {self._unquoted(self.shell.quote_native(root)): self._refused_below(given, call) or []
                     for root, given in zip(command_roots, roots)}
            exclusion_terms.append(" ".join(rg_refused_args(self.shell, in_rg, glob_pattern, cwd=scoped_common)))
        exclusion_globs = " ".join(dict.fromkeys(exclusion_terms))
        exclusion_args = f" {exclusion_globs}" if exclusion_globs else ""
        rg_executable = rg_executable or self.shell.resolve_command("rg")
        if not rg_executable:
            return SearchResult(error="File search requires ripgrep (rg).")
        if order == "modified":
            capability_error = self._modified_rg_capability_error(rg_executable)
            if capability_error:
                return SearchResult(error=capability_error)
        rg = self._quote_executable(rg_executable)
        # rg goes through the roots as given, also when it sorts by path.
        rg_roots = command_roots if order == "modified" else sorted(command_roots, key=_path_order)
        root_args = " ".join(map(self.shell.quote_native, rg_roots))
        # ``--`` terminates options so a dash-prefixed root is never parsed as a flag.
        rg_args = f"{' '.join(_RG_ROW_FLAGS)} -g {self.shell.quote(glob_pattern)}{exclusion_args} -- {root_args}"

        def run(fetch: int, timeout: float) -> _Rows:
            def rg_files(sort: str, most: int, seconds: float) -> _Rows:
                return self._run_rg_rows([f"{rg} --files --{sort} {rg_args}"], most, seconds, nul=True, cd=scoped_common)

            if order == "modified":
                return rg_files("sortr=modified", fetch, timeout)
            return self._names_by_path(rg_files, fetch, timeout, call)

        def split(text: str) -> tuple[list[tuple[str, str]], int]:
            names = _split_names(text)
            if scoped_common:
                names = [name if posixpath.isabs(name) else posixpath.normpath(posixpath.join(scoped_common, name))
                         for name in names]
            return [(name, "") for name in names], 0

        result, records, _ = _read_allowed(run, split, fetch_limit, call)
        if result.error:
            return SearchResult(error=result.error)
        limit_reason = result.limit_reason

        diagnosed = _read_diagnostics(
            result.diagnostics, [self._unquoted(self.shell.quote_native(root)) for root in command_roots])
        all_files = [name for name, _ in records]
        # Permission-denied diagnostics are partial-success signals independent of
        # the exit code: exit 2 = traversal hit unreadable paths (degrade below),
        # exit 124 = timed out while ALSO skipping them (warning rides along).
        skipped = diagnosed.skipped if diagnosed.permission_only else 0
        permission_only = result.exit_code == 2 and diagnosed.permission_only
        warning = _prepend_skipped_paths_warning(skipped, None)
        bounded_sigpipe = result.exit_code == 141 and len(all_files) >= fetch_limit
        if (result.exit_code not in {0, 1, 124} and not bounded_sigpipe
                and not permission_only):
            detail = (self._rejected_input([rg, "--no-config"], None, glob_pattern, call) if result.exit_code == 2
                      else None) or _engine_failure(result.exit_code)
            if order == "modified":
                # ripgrep 14+ was already verified by the capability gate, so this
                # failure is an invocation/traversal error, not a version problem.
                return SearchResult(error=(
                    "Exact modification-time order search failed (ripgrep 14+ "
                    "required for --sortr=modified; the installed rg passed the "
                    f"version check, so this is an invocation failure: {detail}). "
                    "Use order='discovery'."))
            return SearchResult(error=(
                f"File search failed while running ripgrep: {detail}"))
        # rg --files lists files only; supplement with matching directories so
        # empty directories stay discoverable (#54347). Skip the extra traversal
        # when rg already timed out — partial file results must not be presented
        # as a coherent page. Only the single-root path supplements (a multi-root
        # walk is already the merged view across roots).
        if limit_reason != "search_timeout" and isinstance(path, str):
            dirs, directory_limit_reason = self._search_directories_with_find(
                glob_pattern, path, fetch_limit, call, order)
            if dirs:
                existing = set(all_files)
                # rg is authoritative for files. Both lists start with the first names of one order.
                all_files, sort_reason = self._in_order(
                    all_files + [d for d in dirs if d not in existing], order, call)
                directory_limit_reason = directory_limit_reason or sort_reason
            limit_reason = limit_reason or directory_limit_reason
        if permission_only and not all_files:
            warning = f"{warning} {_PERMISSION_SEARCH_HINT}"
        return SearchResult(
            files=all_files[offset:offset + limit], total_count=len(all_files),
            truncated=len(all_files) > offset + limit or bool(limit_reason),
            limit_reason=limit_reason, warning=warning, skipped_count=skipped)

    def _search_content(self, pattern: str, path: str, file_glob: Optional[str],
                        limit: int, offset: int, output_mode: str, context: int,
                        call: Optional[SearchCall] = None) -> SearchResult:
        """Content search: rg, else grep; attaches zero-match steering hints."""
        call = call or SearchCall()
        skip = self._refused_below(path, call)
        if skip is None:
            return SearchResult()
        used_rg = self.shell.has_command('rg')
        if used_rg:
            result = self._search_with_rg(pattern, path, file_glob, limit, offset, output_mode, context,
                                          rg_executable=self.shell.resolve_command("rg") or "rg", call=call,
                                          skip=skip)
        elif self.shell.has_command('grep'):
            result = self._search_with_grep(pattern, path, file_glob, limit, offset, output_mode, context, call,
                                            skip)
        else:
            return SearchResult(
                error="Content search requires ripgrep (rg) or grep. "
                      "Install ripgrep: https://github.com/BurntSushi/ripgrep#installation")
        if (not result.error and result.total_count == 0
                and not result.matches and not result.files and not result.counts):
            try:
                hint = self._zero_match_probe(pattern, path, file_glob, call)
            except Exception:  # health: allow BLE001 -- advisory hint probe must never fail a completed search
                hint = None
            if hint:
                result.warning = hint if not result.warning else f"{result.warning} {hint}"
        # rg auto-enables --multiline for \n patterns, so the line-oriented
        # explanation only applies to the grep fallback.
        if used_rg:
            return result
        return _maybe_warn_line_oriented_newline_pattern(result, pattern)

    def _run_search_pipeline(self, cmd_parts: list[str], output_mode: str, limit: int,
                             offset: int, context: int, warning: Optional[str] = None,
                             line_cap: bool = False, count_cmd: str = "", *, root: str,
                             pattern: str, file_glob: Optional[str], call: SearchCall) -> SearchResult:
        """Run ``cmd_parts | head -n <fetch_limit>`` under pipefail and parse. Extra
        rows report the true total (context mode also emits "--" separators, so
        grab 200 more). pipefail keeps the engine's exit 2 alive across ``| head``
        (a truncating head makes rg exit 0 / grep 141, which the ==2 guard ignores).
        ``line_cap`` appends ``| cut`` for engines without --max-columns (grep): bounds giant
        single-line matches at the pipe layer, past the longest path so the NUL behind the name
        survives; skipped for files_only/count where lines are paths/counts. ``root`` is the search root
        as the engine prints it in front of every path; ``pattern`` and ``file_glob`` are the caller's, to
        check on their own if the engine fails. Rows of refused files are dropped by ``_read_allowed``."""
        fetch_limit = limit + offset + 1 + (200 if context > 0 else 0)
        nul = output_mode == "files_only"

        def run(fetch: int, timeout: float) -> _Rows:
            nonlocal cmd_parts
            if line_cap:  # grep/find pipelines: shell only, with the column cap
                pipeline = f"{' '.join(cmd_parts)} | {_head_records(fetch, nul or bool(count_cmd))}"
                if count_cmd:  # BSD ``grep -c`` ignores --null: name the files, then count each one
                    # A count that fails is ``?``: the row is left out and reported, never paired with the next name.
                    pipeline += (f" | while IFS= read -r -d '' __f; do __n=$({count_cmd} \"$__f\" 2>/dev/null); "
                                 "printf '%s\\000%s\\n' \"$__f\" \"${__n:-?}\"; done")
                elif not nul:
                    pipeline += f" | LC_ALL=C cut -b1-{_PATH_BYTES + _LINE_BYTES}"
                return self._folded_errors(_read_rows(run_command(self.shell, _rows_command(pipeline), timeout)), root)

            def rg_rows() -> _Rows:
                if not nul:
                    return self._run_rg_rows(cmd_parts, fetch, timeout)
                return self._names_by_path(lambda sort, most, seconds: self._run_rg_rows(
                    [cmd_parts[0], f"--{sort}", *cmd_parts[1:]], most, seconds, nul=True), fetch, timeout, call)

            rows = rg_rows()
            # fork (#615): belt-and-braces — rg rejected PCRE2-only syntax the detector
            # does not know; retry once on the PCRE2 engine instead of surfacing a parse error.
            if "--pcre2" not in cmd_parts and _is_pcre2_only_syntax_error(rows.diagnostics):
                cmd_parts = [cmd_parts[0], "--pcre2", *cmd_parts[1:]]
                rows = rg_rows()
            return rows

        def split(text: str) -> tuple[list[tuple[str, str]], int]:
            if nul:
                return [(name, "") for name in _split_names(text)], 0
            return _split_rows(text, "" if line_cap else root)

        rows, records, unreadable = _read_allowed(run, split, fetch_limit, call)

        def rejected_input() -> Optional[str]:
            if line_cap:  # grep reads every --include glob, and ``(?i)`` became its -i
                return self._rejected_input(["grep", "-E"], pattern.removeprefix("(?i)"), None, call)
            flags = [flag for flag in ("--pcre2", "--multiline") if flag in cmd_parts]
            return self._rejected_input([cmd_parts[0], "--no-config", *flags], pattern, file_glob, call)

        return _parse_search_output(rows, records, unreadable, output_mode, limit, offset, context,
                                    warning=warning, fetch_limit=fetch_limit,
                                    diagnosed=_read_diagnostics(rows.diagnostics, [root]),
                                    rejected_input=rejected_input)

    @staticmethod
    def _folded_errors(rows: _Rows, root: str) -> _Rows:
        """``rows`` with the 2 grep exits with after an error, where find made it a 1."""
        failed = rows.exit_code == 1 and _read_diagnostics(rows.diagnostics, [root]).errors
        return rows._replace(exit_code=2) if failed else rows

    def _rejected_input(self, engine: list[str], pattern: Optional[str], glob: Optional[str],
                        call: SearchCall) -> Optional[str]:
        """Which of the caller's own inputs the engine cannot read, or None. Each is given to the engine
        alone, with empty stdin to search, and only the exit code is used: the words are the tool's.
        An engine that fails on a plain ``x`` as well says nothing about the input."""
        def rejected(*args: str) -> bool:
            words = " ".join([*engine, *args, "-"])
            return self.shell.run(
                f"{words} </dev/null", cwd=self.shell.lookup_cwd(), timeout=call.seconds(10)).exit_code == 2

        if rejected("-e", "x"):
            return None
        if pattern is not None and rejected("-e", self.shell.quote(pattern, translate_path=False)):
            try:
                re.compile(pattern)
                why = ""
            except (re.error, OverflowError, RecursionError) as exc:
                why = f" (Python's reading: {exc})"
            return (f"the pattern is not a regular expression the search engine accepts{why}: {pattern}\n"
                    "Put a backslash before a special character such as ( [ { * + ? to match it literally.")
        if glob is not None and rejected("-g", self.shell.quote(glob), "-e", "x"):
            return (f"the search engine does not accept the file glob: {glob}\n"
                    "Look for an unclosed [ or {, a bad range or a trailing backslash; [[] and [{] match a "
                    "literal [ and {.")
        return None

    def _search_with_rg(self, pattern: str, path: str, file_glob: Optional[str],
                        limit: int, offset: int, output_mode: str, context: int,
                        rg_executable: Optional[str] = None,
                        call: Optional[SearchCall] = None, skip: Collection[str] = ()) -> SearchResult:
        """Search using ripgrep."""
        call = call or SearchCall()
        rg_executable = rg_executable or self.shell.resolve_command("rg")
        if not rg_executable:
            return SearchResult(error="Content search requires ripgrep (rg).")
        cmd_parts = [self._quote_executable(rg_executable), "--line-number", "--no-heading", "--with-filename",
                     *_RG_ROW_FLAGS]
        # Giant-single-line containment (cline#13525): a match inside a multi-MB
        # single-line dump makes rg emit the ENTIRE line (``head -n`` counts lines).
        # --max-columns bounds each printed line at the rg layer; --max-columns-preview
        # keeps a truncated prefix so the model still sees the hit. 2000 cols exceeds
        # the 500-char content clamp, so nothing previously visible is lost.
        if output_mode not in ("files_only", "count"):
            cmd_parts.extend(["--max-columns", str(_LINE_BYTES), "--max-columns-preview"])
        # A regex \n hard-errors in line-oriented mode; enable -U up front and say so.
        multiline = _pattern_has_regex_newline(pattern)
        if multiline:
            cmd_parts.append("--multiline")
        # fork (#615): look-around/backrefs need rg's PCRE2 engine; switch up front.
        if _pattern_needs_pcre2(pattern):
            cmd_parts.append("--pcre2")
        if context > 0:
            cmd_parts.extend(["-C", str(context)])
        cmd_parts.extend(self._rg_exclusion_globs(path))
        if file_glob:
            cmd_parts.extend(["--glob", self.shell.quote(file_glob)])
        # rg is a native Windows binary (winget/cargo/choco): needs C:/... not MSYS /c/...
        native_root = self.shell.quote_native(path)
        if call.refused:
            cmd_parts.extend(rg_refused_args(self.shell, {self._unquoted(native_root): list(skip)}, file_glob))
        if output_mode in _OUTPUT_MODE_FLAGS:
            cmd_parts.append(_OUTPUT_MODE_FLAGS[output_mode])
        # Quoting protects shell syntax, not rg's option parser (also on native argv).
        cmd_parts.extend(["-e", self.shell.quote(pattern, translate_path=False), "--"])
        cmd_parts.append(native_root)
        ml_note = (
            "Pattern contains \\n — multiline mode (-U) was enabled automatically "
            "so the regex can match across line boundaries."
        ) if multiline else None
        result = self._run_search_pipeline(cmd_parts, output_mode, limit, offset, context, warning=ml_note,
                                           root=self._unquoted(native_root), pattern=pattern, file_glob=file_glob,
                                           call=call)
        if not multiline and context == 0:  # context rows don't match: windowing them rescans the file
            self._window_long_matches(result, pattern, rg_executable, call)
        return result

    def _window_long_matches(self, result: SearchResult, pattern: str, rg_executable: str,
                             call: SearchCall) -> None:
        """A long matched line previewed its first 500 characters, which in a minified bundle or a
        JSON dump rarely include the match. One fenced shell call re-reads only a byte window per
        row: rg (``-n -o -b -E none``, the caller's pattern unchanged, columns capped) reports the first
        match's absolute byte offset on that line in the file's RAW bytes (no BOM transcoding, so
        the offset is the one ``tail -c`` seeks), and ``tail -c | head -c`` streams the bytes
        around it, base64-wrapped so a cut multibyte character is trimmed here instead of turning
        into U+FFFD. Nothing buffers the whole line and Python never evaluates the pattern. Rows
        whose window does not come back keep their head preview."""
        long_rows = [m for m in result.matches if len(m.content) >= _PREVIEW_CHARS][:_MATCH_WINDOW_ROWS]
        if not long_rows or call.expired():
            return
        half = (_PREVIEW_CHARS - 6) // 2
        span = 4 * half  # bytes on each side: room for `half` characters of 4-byte UTF-8
        rg, pat = self._quote_executable(rg_executable), self.shell.quote(pattern, translate_path=False)
        reads = []
        for m in long_rows:
            path, rg_path = self.shell.quote(m.path), self.shell.quote_native(m.path)  # rg is native
            reads.append(
                f"o=$({rg} -n -o -b -E none --max-columns 64 -e {pat} -- {rg_path} 2>/dev/null | grep -m1 '^{m.line_number}:'"
                f" | cut -d: -f2); case \"$o\" in ''|*[!0-9]*) ;; *) s=$((o > {span} ? o - {span} : 0)); "
                f"echo $((o - s)); tail -c +$((s + 1)) -- {path} 2>/dev/null | head -c {2 * span} | base64;; esac")
        segments, _, _ = self.shell.fenced_read(*reads, timeout=call.seconds(_SEARCH_SECONDS))
        for m, out in zip(long_rows, segments or ()):
            window = _match_window(out, half, span)
            if window:
                m.content = window

    def _grep_cmd(self, head: list[str], pattern: str, output_mode: str, context: int,
                  file_glob: Optional[str] = None) -> list[str]:
        """``head`` + context/include/mode flags + quoted pattern (argument order is fixed)."""
        parts = [*head, "--null"]
        if output_mode not in _OUTPUT_MODE_FLAGS:
            parts.append("-I")  # "Binary file x matches" is a stdout line without a NUL in older grep
        # rg honours an inline ``(?i)``; POSIX ERE has no inline flags (grep warns and
        # matches nothing), so the documented case-insensitive prefix becomes ``-i``.
        if pattern.startswith("(?i)"):
            pattern = pattern[len("(?i)"):]
            parts.append("-i")
        if context > 0:
            parts.extend(["-C", str(context)])
        if file_glob:
            parts.extend(["--include", self.shell.quote(file_glob)])
        if output_mode in _OUTPUT_MODE_FLAGS:
            parts.append("-l")  # count mode counts each named file afterwards
        # Shared by ordinary recursion and find -exec's pruned search.
        parts.extend(["-e", self.shell.quote(pattern, translate_path=False), "--"])
        return parts

    def _grep_count_cmd(self, pattern: str, output_mode: str) -> str:
        """The per-file ``grep -c`` of a count search (a file name follows), or ""."""
        if output_mode != "count":
            return ""
        case = "-i " if pattern.startswith("(?i)") else ""
        return f"grep -cE {case}-e {self.shell.quote(pattern.removeprefix('(?i)'), translate_path=False)} --"

    def _search_with_grep(self, pattern: str, path: str, file_glob: Optional[str],
                          limit: int, offset: int, output_mode: str, context: int,
                          call: Optional[SearchCall] = None, skip: Collection[str] = ()) -> SearchResult:
        """Fallback search using grep."""
        call = call or SearchCall()
        # grep's --exclude-dir matches BASENAMES anywhere, so it can't express "only
        # the home-level Downloads"; route pruning through find's path-scoped -prune.
        protected_paths = self._protected_prune_paths(path)
        # grep applies --exclude-dir='.*' to the command-line root too (GNU grep: to
        # every component of it), so a search rooted under a hidden dir such as
        # ~/.hermes returns nothing (#18473); find's -prune only sees descendants. Refused places take that
        # lane too, unless they lie in a hidden dir, which is skipped anyway (~ holds ~/.hermes).
        if (protected_paths or self._root_under_hidden_dir(path)
                or any(not re.search(r"(?:^|/)\.[^/]*/", place) for place in skip)):
            return self._search_with_grep_pruned(
                pattern, path, file_glob, limit, offset, output_mode, context, protected_paths, call, skip)
        # -H forces filenames; -E matches rg regex behavior; --exclude-dir='.*'
        # mirrors rg's hidden-dir default (.git/, .hub/index-cache/, ...).
        cmd_parts = self._grep_cmd(["grep", "-rnHE", "--exclude-dir='.*'"], pattern, output_mode, context, file_glob)
        if call.refused:  # behind --include: the last match decides
            cmd_parts[-3:-3] = [f"--exclude={self.shell.quote(name)}" for name in refused_name_globs()]
        # --exclude-dir applies to the root too, so "." would be excluded by '.*';
        # anchor relative paths at the shell's live $PWD.
        is_absolute = path.startswith(("/", "\\\\")) or bool(re.match(r"^[A-Za-z]:[\\/]", path))
        if is_absolute:
            search_root = self.shell.quote(path)
        else:
            relative_path = path.removeprefix("./")
            search_root = '"$PWD"'
            if relative_path not in {"", "."}:
                search_root += f"/{self.shell.quote(relative_path)}"
        cmd_parts.append(search_root)
        printed_root = self._unquoted(self.shell.quote(path)) if is_absolute else self.shell.cwd
        return self._run_search_pipeline(cmd_parts, output_mode, limit, offset, context, line_cap=True,
                                         root=printed_root, pattern=pattern, file_glob=file_glob,
                                         count_cmd=self._grep_count_cmd(pattern, output_mode), call=call)

    def _search_with_grep_pruned(self, pattern: str, path: str, file_glob: Optional[str],
                                 limit: int, offset: int, output_mode: str, context: int,
                                 protected_paths: list[str], call: SearchCall,
                                 skip: Collection[str]) -> SearchResult:
        """grep fallback via ``find ... -prune -exec grep {} +``, used when the root needs
        path-scoped pruning (macOS protected dirs) or is itself under a dot-directory
        (#18473: grep's ``--exclude-dir='.*'`` would drop the root). find folds grep's exit
        code into 1: see ``_folded_errors``."""
        grep_parts = self._grep_cmd(["grep", "-nHE"], pattern, output_mode, context)
        root = find_operand(path or ".")
        q_root = self.shell.quote(root)
        # ``-H``: follow a symlink handed in as the OPERAND (and only the operand). Without
        # it ``find <link> -type f`` tests the link itself and hands grep nothing, so a
        # symlinked root answered a confident ``total_count: 0`` on every platform (#116270).
        # find runs grep only when it has a file for it: a pattern grep cannot read is found out first.
        check = [*self._grep_cmd(["grep", "-qE"], pattern, "files_only", 0), "/dev/null; [ $? -ne 2 ] || exit 2;"]
        find_parts = ["{", *check, "find", "-H", q_root]
        if protected_paths:
            find_parts.extend([self._prune_expr(protected_paths), "-o"])
        if call.refused:
            find_parts.extend([find_refused_prune(self.shell, {root: list(skip)}), "-o"])
        find_parts.extend([self._hidden_prune_expr([q_root]), "-o", "-type f"])
        if file_glob:
            find_parts.extend(["-name", self.shell.quote(file_glob)])
        # stderr stays attached (``_exec`` merges it into stdout): find's
        # ``Permission denied`` lines must reach the parser so an unreadable
        # subtree beside a readable match is reported, not silently dropped.
        find_parts.extend(["-exec", *grep_parts, "{}", "+;", "}"])
        return self._run_search_pipeline(find_parts, output_mode, limit, offset, context, line_cap=True,
                                         root=self._unquoted(q_root), pattern=pattern, file_glob=file_glob,
                                         count_cmd=self._grep_count_cmd(pattern, output_mode), call=call)
