"""Isolation for the fork canaries: they run as one process (the deploy gate), in any order.

Each test gets back what it changed directly in process-wide state: ``os.environ``, the kanban worker table, the
delegation completion queue and the logging set-up. Modules are looked up in ``sys.modules`` and never imported here,
so a canary about what an entry point imports still sees a clean start.

By design, logging set up before the first canary (at collection) is dropped and not rebuilt afterwards. That cannot
matter in the two ways these files are run: the directory as one process, and ``scripts/run_tests_parallel.py`` with
one process per file. Every test in such a process is a canary. Only a hand-made run that puts other directories
after this one would see it.
"""

import logging
import os
import sys

import pytest

_PYTEST_KEYS = {"PYTEST_CURRENT_TEST"}  # pytest's own, rewritten between a test's phases


def _tables():
    """The kanban worker registries that are loaded, as mutable dicts. One that a merge moved or renamed is skipped:
    its own canary must go red, not every canary's set-up."""
    kb = sys.modules.get("hermes_cli.kanban_db")
    if kb is None:
        return []
    return [t for name in ("_worker_processes", "_worker_identities", "_recent_worker_exits")
            if (t := getattr(kb, name, None)) is not None]


def _completion_queue():
    registry = sys.modules.get("tools.process_registry")
    return registry.process_registry.completion_queue if registry is not None else None


def _drop_log_queue():
    """Stop hermes's log listener: its thread would format a later test's records into this test's home."""
    hermes_logging = sys.modules.get("hermes_logging")
    if hermes_logging is not None:
        hermes_logging._reset_queued_handlers()
        hermes_logging._logging_initialized = False


@pytest.fixture(autouse=True)
def _restore_process_state():
    _drop_log_queue()  # importing hermes_cli.main sets one up: without this only the first test would have it
    env = {k: v for k, v in os.environ.items() if k not in _PYTEST_KEYS}
    tables = [(table, dict(table)) for table in _tables()]
    queue = _completion_queue()
    queued = list(queue.queue) if queue is not None else []
    root = logging.getLogger()
    handlers, level, disabled = list(root.handlers), root.level, logging.root.manager.disable
    yield
    for key in set(os.environ) - set(env) - _PYTEST_KEYS:
        del os.environ[key]
    for key, value in env.items():
        if os.environ.get(key) != value:
            os.environ[key] = value

    known = {id(table) for table, _ in tables}
    for table, before in tables + [(t, {}) for t in _tables() if id(t) not in known]:
        table.clear()
        table.update(before)

    for q in {id(q): q for q in (queue, _completion_queue()) if q is not None}.values():
        with q.mutex:
            q.queue.clear()
            q.queue.extend(queued if q is queue else [])

    _drop_log_queue()
    for handler in [h for h in root.handlers if h not in handlers]:
        root.removeHandler(handler)
    for handler in [h for h in handlers if h not in root.handlers]:
        root.addHandler(handler)
    root.setLevel(level)
    logging.disable(disabled)


@pytest.fixture(autouse=True)
def _no_host_tmux(monkeypatch):
    """Finishing a card asks tmux for ``swarm-<assignee>`` and kills that session when its pane is dead. The host's
    tmux server is not a test's to ask, whatever the assignee is called."""
    import subprocess

    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            if isinstance(args, (list, tuple)) and args and os.path.basename(str(args[0])) == "tmux":
                raise FileNotFoundError(2, "no tmux in the fork canaries", "tmux")
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)


@pytest.fixture(autouse=True)
def _no_inherited_git_repository(monkeypatch):
    """Run from a git hook, GIT_DIR and GIT_INDEX_FILE name the caller's repository, and ``git -C <temp repo> add``
    would write to that index."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
