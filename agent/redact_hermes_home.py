"""Hermes-home tests for agent.redact's secret-file detection: which file names, and the resolved home."""

import os

_SECRET_NAMES = frozenset({"config.yaml", "mem0.json", "auth.json", "auth.json.corrupt"})
# ``config.yaml.good.<stamp>`` / ``.corrupt.<stamp>`` copies Hermes writes under ``backups/config/``, and
# ``.bak*`` copies of the JSON credential files: same contents, same secrets.
_SECRET_COPY_PREFIXES = ("config.yaml.good.", "config.yaml.corrupt.", "mem0.json.bak", "auth.json.bak")


def is_hermes_secret_name(name: str) -> bool:
    """True for a lowercased basename that holds credentials when it sits in the Hermes home."""
    return name in _SECRET_NAMES or name.startswith(_SECRET_COPY_PREFIXES)


def _is_under_hermes_home(path: str) -> bool:
    """True when an absolute path sits under the active Hermes home or root.

    The default home's basename is an installation detail — ``.hermes`` on POSIX, ``hermes``
    under ``AppData/Local`` on Windows — and a resolved path never spells ``$HERMES_HOME``,
    so the literal-segment test in ``_is_secret_file_arg`` cannot see a native Windows path.
    Compare against the resolved homes instead. Only reached for an
    ``is_hermes_secret_name`` basename, so the resolve cost stays off the per-token command scan.
    """
    from agent.file_safety import _hermes_dirs
    from terminal_backends.hosted_scope import sandbox_lexical_path
    # A hosted path names a file in the sandbox: judged as written (never empty), not resolved on this host.
    try:
        target = os.path.normcase(sandbox_lexical_path(path) or os.path.realpath(os.path.expanduser(path)))
    except (OSError, ValueError):
        return False
    for home in _hermes_dirs():
        try:
            base = os.path.normcase(os.path.realpath(str(home)))
        except (OSError, ValueError):
            continue
        if target == base or target.startswith(base + os.sep):
            return True
    return False
