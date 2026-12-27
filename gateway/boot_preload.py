"""Import every first-party module at gateway boot so the process runs ONE code snapshot.

A gateway is long-lived and its ``sys.modules`` is frozen at boot, but a module
imported lazily (inside a function body) is read from DISK at first use.  If the
checkout fast-forwards in between (restarts are batched, so that window is
normal), the lazily-imported module comes from the NEW commit and binds against
OLD dependencies already cached in ``sys.modules`` -> ``ImportError: cannot
import name ...`` on every call through that path (Aegis, 2026-09-28:
``agent.chat_completion_helpers`` new, ``agent.fork_ext.relay_headers`` old).

``run_boot_preload()`` is called by ``gateway.run.start_gateway`` before MCP
discovery, while the tree on disk still matches what booted, and imports every
module under the first-party roots.  ``HERMES_GATEWAY_BOOT_PRELOAD=0`` turns it off
(read at boot).  Every later lazy import then hits ``sys.modules`` instead of
disk.  It is deliberately a deterministic walk, not a curated list: a new lazy
import site is covered the moment its target lives under a walked root.
``tests/gateway/test_boot_preload.py`` pins that with an AST lint.

Best-effort: a module that fails to import is logged at WARNING and skipped;
boot never aborts because of the preload.  One exception to the WARNING: a
``ModuleNotFoundError`` for a module OUTSIDE the first-party tree (an optional
extra such as ``acp`` for ``acp_adapter``, absent from the runtime venv) is a
reasoned skip, not breakage.  It is counted under ``skipped``, not ``failed``,
and logged once at INFO per (first-party package, missing dependency).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
import time
from pathlib import Path
from typing import Iterator

from hermes_cli._startup_fast import project_root_str

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(project_root_str())

PRELOAD_ENV = "HERMES_GATEWAY_BOOT_PRELOAD"  # 0/false/no/off disables; default on

# First-party packages (mirrors [tool.setuptools.packages.find] in pyproject.toml).
PRELOAD_PACKAGES: tuple[str, ...] = (
    "agent",
    "tools",
    "hermes_cli",
    "gateway",
    "tui_gateway",
    "cron",
    "acp_adapter",
    "plugins",
    "providers",
    "hermes_platform",
    "pm",
    "approval",
    "bots",
    "browser",
    "fabric",
    "hermes_agent",
    "hermes_sdk",
    "hermes_secret_port",
    "persistence",
    "session_rules",
    "speech",
    "terminal_backends",
    "utils",
)

# Modules whose import has side effects that are unsafe inside a running
# gateway.  Every entry needs its reason.  Always skipped as well (see
# ``is_excluded``): ``*.__main__`` (importing one runs that package's CLI) and
# in-tree test modules (``tests``/``test_*``/``conftest``), which are not runtime
# code and import their siblings through pytest's sys.path.
# Never list a module the gateway itself imports: that does not avoid its side effects, it only moves
# them to after the adapters connect, when the checkout may have moved.  tui_gateway.server was listed
# while every gateway imported it for the Group Chat worker, and its agent builds import
# tui_gateway.entry (t_4e094767).  entry installs signal handlers only when imported on the main thread.
EXCLUDED_MODULES: dict[str, str] = {
    "plugins.memory.mem0.live_e2e_capture": (
        "ad-hoc live E2E script: inserts a worktree path into sys.path at import, "
        "which makes its flat modules importable under a second name"
    ),
    "pm.launch": (
        "PM CLI entry after interpreter selection: mutates sys.path and imports truststore at "
        "import; only ever run as a subprocess, never inside a gateway"
    ),
    "tools.dev_probes": (
        "operator-run dev probes (no __init__.py: never imported by tool discovery); "
        "boomerang_v2_inv4_probe inserts its own directory into sys.path at import"
    ),
    "repro_rollback_store": (
        "repro script: runs `git show` in a subprocess and executes the result at import"
    ),
    "repro_executor_slot_leak": "repro script: mutates sys.path at import and is run standalone",
}


def is_excluded(name: str) -> bool:
    if name in EXCLUDED_MODULES:
        return True
    parts = name.split(".")
    leaf = parts[-1]
    return (
        leaf == "__main__"
        or leaf == "conftest"
        or leaf.startswith("test_")
        or any(p in ("tests", "test") for p in parts)
    )


def top_level_modules(project_root: Path = _PROJECT_ROOT) -> list[str]:
    """First-party single-file modules: every ``<root>/*.py`` except ``setup.py``.

    Mirrors ``setup.py::_root_py_modules`` (upstream 283c4f058c5 derives the wheel's
    root modules from the tree; the static ``py-modules`` list is gone). Sealed/wheel
    installs have no pyproject next to the code; they return ``[]`` (their tree is not
    a git checkout that can fast-forward underneath us).
    """
    pyproject = project_root / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        return sorted(
            p.stem for p in project_root.iterdir()
            if p.suffix == ".py" and p.is_file() and p.name != "setup.py" and p.stem.isidentifier()
        )
    except OSError as exc:  # pragma: no cover - defensive
        logger.warning("boot preload: could not list root modules under %s: %s", project_root, exc)
        return []


_SKIP_DIRS = frozenset({"__pycache__", "node_modules"})


def _has_python(directory: Path) -> bool:
    return any(
        p.suffix == ".py" and not _SKIP_DIRS.intersection(p.relative_to(directory).parts)
        for p in directory.rglob("*.py")
    )


def _walk_package(pkg_dir: Path, prefix: str) -> Iterator[str]:
    """Filesystem walk of one package directory, sorted for determinism.

    Unlike ``pkgutil.walk_packages`` it never imports a package just to list
    it (so an excluded ``tests`` package is never executed), and it descends
    into namespace packages (directories without ``__init__.py``, e.g.
    ``agent/fork_ext`` and ``plugins/platforms``), which ``pkgutil`` skips.
    """
    for entry in sorted(pkg_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name in _SKIP_DIRS:
            continue
        if entry.is_file():
            if entry.suffix != ".py" or entry.name == "__init__.py":
                continue
            name = prefix + entry.stem
            if "." not in entry.stem and not is_excluded(name):
                yield name
        elif entry.is_dir() and "." not in entry.name:
            name = prefix + entry.name
            if is_excluded(name):
                continue
            if (entry / "__init__.py").is_file() or _has_python(entry):
                yield name
                yield from _walk_package(entry, name + ".")


def iter_preload_names(project_root: Path = _PROJECT_ROOT) -> Iterator[str]:
    """Every first-party module name the preload covers, excluded ones skipped."""
    for mod in top_level_modules(project_root):
        if not is_excluded(mod):
            yield mod
    for pkg_name in PRELOAD_PACKAGES:
        pkg_dir = project_root / pkg_name
        if not (pkg_dir / "__init__.py").is_file():
            continue
        yield pkg_name
        yield from _walk_package(pkg_dir, pkg_name + ".")


def _missing_third_party_root(exc: BaseException, root_names: set[str], project_root: Path) -> str | None:
    """Root of the missing module when ``exc`` is an absent THIRD-PARTY dependency, else None.

    A missing first-party module (deleted or renamed in-tree) is real breakage
    and stays a failure.
    """
    if not isinstance(exc, ModuleNotFoundError) or not exc.name:
        return None
    root = exc.name.split(".", 1)[0]
    if root in root_names or (project_root / root).exists() or (project_root / f"{root}.py").exists():
        return None
    return root


def preload_first_party_modules(project_root: Path = _PROJECT_ROOT) -> dict:
    """Import every first-party module not yet in ``sys.modules``.

    Returns ``{"modules": <newly imported first-party>, "failed": <count>,
    "errors": {<module>: <exception type>}, "skipped": {<module>: <missing
    optional dependency>}, "elapsed_ms": <int>}``.
    """
    started = time.perf_counter()
    before = set(sys.modules)
    root_names = set(PRELOAD_PACKAGES) | set(top_level_modules(project_root))
    errors: dict[str, str] = {}
    skipped: dict[str, str] = {}  # module -> missing third-party root
    for name in iter_preload_names(project_root):
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        except BaseException as exc:  # noqa: BLE001 - SystemExit from a stray CLI must not end boot
            if isinstance(exc, KeyboardInterrupt):
                raise
            missing = _missing_third_party_root(exc, root_names, project_root)
            if missing:
                skipped[name] = missing
                continue
            errors[name] = type(exc).__name__
            logger.warning("boot preload: import of %s failed: %s: %s", name, type(exc).__name__, exc)
    by_pkg: dict[tuple[str, str], list[str]] = {}
    for name, missing in skipped.items():
        by_pkg.setdefault((name.split(".", 1)[0], missing), []).append(name)
    for (pkg, missing), names in sorted(by_pkg.items()):
        logger.info(
            "boot preload: skipped %s (%d module(s)): optional dependency %r is not installed",
            pkg, len(names), missing,
        )
    loaded = [m for m in set(sys.modules) - before if m.split(".", 1)[0] in root_names]
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "PHASE=boot_preload modules=%d failed=%d skipped=%d elapsed_ms=%d",
        len(loaded), len(errors), len(skipped), elapsed_ms,
    )
    try:
        from gateway.code_skew import record_preload

        record_preload(len(loaded))
    except Exception:
        pass
    return {
        "modules": len(loaded),
        "failed": len(errors),
        "errors": errors,
        "skipped": skipped,
        "elapsed_ms": elapsed_ms,
    }


# Set while this process boots, from before the session authority exists until the preload is over.
_turns_held: asyncio.Event | None = None


def hold_turns() -> None:
    """From here until ``release_turns``, no session drain claims a turn.

    A turn imports lazily in its own thread. Two threads inside one import cycle end in
    ``_DeadlockError`` (or a half-initialized module), so a turn that overlaps the preload can fail on
    any module. One order for all of them: the preload finishes, then turns start. Turns that do not go
    through a session drain start from ``runner.start()``, which already runs after the preload.
    """
    global _turns_held
    _turns_held = asyncio.Event()


def release_turns() -> None:
    """End the hold (idempotent). Called on the loop that called ``hold_turns``."""
    global _turns_held
    held, _turns_held = _turns_held, None
    if held is not None:
        held.set()


async def wait_for_turns() -> bool:
    """Wait out the hold; True when there was one."""
    held = _turns_held
    if held is None:
        return False
    await held.wait()
    return True


def run_boot_preload() -> None:
    """Gateway boot entry point: preload unless switched off, then check the checkout held still.

    Call it off the main thread: ``tui_gateway.entry`` replaces the signal handlers when imported there.
    The commit is compared with the one ``start_gateway`` recorded on entry. If it changed, this
    process already mixes two versions; that is one ERROR line and nothing else happens.
    """
    if os.environ.get(PRELOAD_ENV, "").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("PHASE=boot_preload off (%s)", PRELOAD_ENV)
        return
    preload_first_party_modules()
    from gateway.code_skew import detect_code_skew

    moved = detect_code_skew()
    if moved:
        logger.error(
            "PHASE=boot_preload checkout moved during boot: %s -> %s; this process may mix both versions", *moved)
