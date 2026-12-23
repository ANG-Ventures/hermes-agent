"""The environment for a Hermes process a test or eval spawns with a rebuilt env.

Harnesses that make a child "look like a real install" rebuild its env from a
short host allowlist (``PATH``/``LANG``/``TZ``) or strip every ``HERMES_*``
variable. Both shapes also drop the opt-outs ``tests/conftest.py`` sets for the
whole suite, and a Hermes boot in a fresh home without them spawns the detached
default-plugins installer: it outlives the child, provisions a PM runtime into
the temp home and races the test's cleanup (``Directory not empty``) while
loading the runner. Building the env here keeps those opt-outs in every child.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable

from tests.e2e.environ_snapshot import environ_snapshot

#: Suite-wide guards a spawned Hermes child must keep, with the value used when
#: the parent does not carry one (an eval run outside pytest).
#: ``HERMES_DISABLE_LAZY_INSTALLS`` stops on-demand installs and the boot-time
#: default-plugins installer. ``HERMES_TEST_ISOLATION`` is deliberately not here:
#: it also turns on strict tui_gateway contract checks, which changes what the
#: child answers, and the state.db guard already finds a pytest ancestor.
SUITE_OPT_OUTS: dict[str, str] = {
    "HERMES_DISABLE_LAZY_INSTALLS": "1",
}


def hermes_child_env(keep: Iterable[str] | Callable[[str], bool], **overrides: str) -> dict[str, str]:
    """Host vars selected by ``keep``, then the suite opt-outs, then ``overrides``.

    ``keep`` is either the names to copy from ``os.environ`` (the allowlist
    shape) or a predicate over every name (the scrub shape, e.g.
    ``lambda k: not k.startswith("HERMES_")``). The opt-outs come after it so a
    scrub cannot drop them; ``overrides`` come last so a test of the installer
    itself can turn installs back on.
    """
    # The allowlist shape also keeps the harness's glibc arena limit: the child inherits the harness's
    # address-space cap, and without the limit a gateway on a host with many cores runs out of it at
    # about 80 threads ("can't start new thread").
    wanted = keep if callable(keep) else frozenset((*keep, "MALLOC_ARENA_MAX")).__contains__
    # A snapshot, not ``os.environ.items()``: pool threads call this while the main thread's
    # hermetic fixture sets and deletes variables.
    env = {name: value for name, value in environ_snapshot().items() if wanted(name)}
    env.update({name: os.environ.get(name) or default for name, default in SUITE_OPT_OUTS.items()})
    # The child inherits the suite's RLIMIT_AS (tests/_fixtures/bounds.py). Without its arena cap a daemon with
    # ~80 threads reserves 64 MiB of address space for each and dies on "can't start new thread".
    if arenas := os.environ.get("MALLOC_ARENA_MAX"):
        env["MALLOC_ARENA_MAX"] = arenas
    env.update(overrides)
    return env


def prebuilt_tui_env(tui_dir: os.PathLike[str] | str) -> dict[str, str]:
    """Env overrides for launching a prebuilt ``hermes --tui`` bundle with lazy installs off."""
    env = {"HERMES_TUI_DIR": os.fspath(tui_dir)}
    node = shutil.which("node")
    if node:
        env["HERMES_NODE"] = node
    return env
