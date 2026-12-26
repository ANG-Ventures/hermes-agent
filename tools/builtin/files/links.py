"""Where links on a remote backend lead. The checks run on this host and cannot follow them from here."""

from typing import TYPE_CHECKING

from tools.builtin.files.models import _strip_terminal_fence_leaks

if TYPE_CHECKING:
    from tools.builtin.files.operations import Shell

# The part of the path that exists is resolved and the rest put back: a write creates missing folders. Resolved as
# ``_atomic_write`` resolves its target.
_LEADS_TO = (
    'p={path}; s=; while [ ! -e "$p" ] && [ ! -L "$p" ] && [ "$p" != / ]; do '
    's="/${{p##*/}}$s"; p="${{p%/*}}"; p="${{p:-/}}"; done; '
    'r="$(readlink -f "$p" 2>/dev/null || realpath "$p" 2>/dev/null)" && printf \'%s\\n\' "${{r%/}}$s"')


def lead_to(shell: "Shell", paths: list[str]) -> dict[str, str]:
    """Each of the absolute *paths* that leads elsewhere through a link, and where, in one command. A path the backend
    cannot resolve is left out: only its own spelling can be judged. ``ValueError`` when the command itself got no
    answer (a timeout, a cut-off reply)."""
    opened = [shell.expand_path(path) for path in paths]
    # From "/": the shared shell may be in a folder that is gone.
    segments, _status, reply = shell.fenced_read(
        *(_LEADS_TO.format(path=shell.quote(path)) for path in opened), cwd="/")
    if segments is None:
        if reply.exit_code or reply.stdout:
            raise ValueError(f"The terminal backend did not say where {paths[0]!r} leads, so nothing was done. Try again.")
        return {}  # it took the command and said nothing: no shell ran it
    found = [_strip_terminal_fence_leaks(segment).removesuffix("\n") for segment in segments]
    return {path: real for path, own, real in zip(paths, opened, found) if real.startswith("/") and real != own}
