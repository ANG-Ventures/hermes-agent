"""What a search leaves out because the read rules refuse it, in the words of rg and find.

The engine must not read such a file at all: dropping its rows afterwards costs time per match, and a full
output buffer or an early stop would show that there were some. What no path can state is left to the check on
every row (``search._read_allowed``): device and process files, an env name spelled with a Unicode letter that
folds to ASCII, and files reached through a link (a ``--follow`` in the user's ripgrep config).
"""

import fnmatch
import os
import re
import sys
from typing import TYPE_CHECKING, Optional

from agent.file_safety import (
    _BLOCKED_PROJECT_ENV_BASENAMES, _resolve_target, deny_key, get_read_block_error, read_denied_places)

if TYPE_CHECKING:
    from tools.builtin.files.operations import Shell

# The file names the read rules refuse anywhere, as globs that match them in any case.
REFUSED_NAME_GLOBS = [re.sub("[a-z]", lambda c: f"[{c[0]}{c[0].upper()}]", name)
                      for name in sorted(_BLOCKED_PROJECT_ENV_BASENAMES)]
# A file type, not a glob: a glob would also skip a readable folder of that name (a ``.env`` virtualenv).
# A ``file_glob`` outranks a file type: see ``rg_refused_args``.
_REFUSED_TYPE = [*(f"--type-add 'refusedenv:{name}'" for name in REFUSED_NAME_GLOBS), "--type-not refusedenv"]
_FOLDS_CASE = sys.platform in ("darwin", "win32")  # as ``deny_key`` compares


def _may_name_refused(file_glob: str) -> bool:
    """Whether ``file_glob`` could select a file of a refused name. Braces, classes and escapes count as yes."""
    last = file_glob.casefold().rsplit("/", 1)[-1]
    return bool(re.search(r"[\[{\\]", last)) or any(
        fnmatch.fnmatchcase(name, last) for name in _BLOCKED_PROJECT_ENV_BASENAMES)


def _below(root: str, relative: str) -> str:
    """The path an engine prints for ``relative`` below the search ``root`` it was given."""
    return f"{root.rstrip('/')}/{relative}"


def refused_below(shell: "Shell", root: str) -> Optional[list[str]]:
    """The refused places below ``root``, relative to it; None when ``root`` itself is refused."""
    native = shell.native_path(root)
    if get_read_block_error(native) and not (shell.host_fs and os.path.isdir(native)):
        return None
    target = _resolve_target(native)
    if target is None:
        return []
    top = [deny_key(part) for part in target.parts]
    found = []
    for place in read_denied_places():
        parts = [deny_key(part) for part in place.parts]
        if top[:len(parts)] == parts:
            return None
        if parts[:len(top)] == top and (not shell.host_fs or os.path.lexists(place)):
            found.append("/".join(place.parts[len(top):]))
    return found


def rg_refused_args(shell: "Shell", skip: dict[str, list[str]], file_glob: Optional[str],
                    cwd: Optional[str] = None) -> list[str]:
    """rg arguments that leave out every refused name and, for each root in ``skip``, the places
    ``refused_below`` found there. They go behind the caller's ``file_glob``: the last matching glob
    decides. ``cwd`` is where rg runs, when that is not the session directory."""
    globs = []
    if file_glob and file_glob[0] != "!" and file_glob[-1] != "/" and _may_name_refused(file_glob):
        # The names are skipped as globs, then the folders ``file_glob`` had selected are let in again.
        globs += [("--glob", f"!{name}") for name in REFUSED_NAME_GLOBS] + [("--glob", f"{file_glob}/")]
    cwd = cwd or shell.lookup_cwd() or shell.cwd
    # rg matches a glob against the path as printed, but without a leading ``./`` or its own directory.
    bases = {base.rstrip("/") + "/" for base in (cwd, os.path.realpath(cwd))}
    for path in (_below(root, place) for root, places in skip.items() for place in places):
        for text in (path.removeprefix("./"), *(path[len(base):] for base in bases if path.startswith(base))):
            # The first ``/`` anchors the glob at the start of that path and is not part of it.
            literal = re.sub(r"[\[\]*?{}\\\s]", lambda c: f"[{c[0]}]", text)
            globs.append(("--iglob" if _FOLDS_CASE else "--glob", f"!/{literal}"))
    return [*_REFUSED_TYPE, *(word for flag, glob in globs for word in (flag, shell.quote(glob)))]


def find_refused_prune(shell: "Shell", skip: dict[str, list[str]]) -> str:
    """find clause that skips every refused name and, for each root in ``skip``, its refused places."""
    flag = "-ipath" if _FOLDS_CASE else "-path"
    paths = [re.sub(r"([\[\]*?\\])", r"\\\1", _below(root, place))
             for root, places in skip.items() for place in places]
    refused_paths = "".join(f"{flag} {shell.quote(path)} -o " for path in paths)
    names = " -o ".join(f"-iname {name}" for name in sorted(_BLOCKED_PROJECT_ENV_BASENAMES))
    return f"\\( {refused_paths}! -type d \\( {names} \\) \\) -prune"
