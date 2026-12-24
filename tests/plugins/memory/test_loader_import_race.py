"""Two threads loading one memory provider both get it (the twin of
tests/context_engine/test_loader_import_race.py).

The loader puts the module in ``sys.modules`` before running it. Unserialized, a second child agent finds
the half-run module there, sees no ``register`` and goes on with no memory provider. Two locks prevent it:
the fork's ``_LOAD_LOCK`` and upstream's per-module lock in ``plugins/plugin_loader.py``; red without both."""

from __future__ import annotations

import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor

import plugins.memory as memory_plugins

_COORD = "_hermes_test_memory_race_coord"


def test_a_concurrent_load_never_sees_a_half_run_provider(tmp_path, monkeypatch):
    coord = types.ModuleType(_COORD)
    coord.in_exec, coord.release = threading.Event(), threading.Event()
    monkeypatch.setitem(sys.modules, _COORD, coord)
    provider_dir = tmp_path / "racemem"
    provider_dir.mkdir()
    (provider_dir / "__init__.py").write_text(
        "import sys\n"
        f"_c = sys.modules[{_COORD!r}]\n"
        "_c.in_exec.set()\n"
        "_c.release.wait(0.5)\n"
        "from tests.agent.test_memory_provider import FakeMemoryProvider\n"
        "def register(ctx):\n"
        "    ctx.register_memory_provider(FakeMemoryProvider('racemem'))\n",
        encoding="utf-8")
    monkeypatch.setattr(memory_plugins, "_MEMORY_PLUGINS_DIR", tmp_path)

    def second():
        assert coord.in_exec.wait(10), "the provider module never started"
        return memory_plugins.load_memory_provider("racemem", register_skills=False)

    try:
        with ThreadPoolExecutor(2) as pool:
            late = pool.submit(second)
            first = pool.submit(memory_plugins.load_memory_provider, "racemem", register_skills=False)
            loaded = [first.result(30), late.result(30)]
    finally:
        sys.modules.pop("plugins.memory.racemem", None)
    assert [getattr(provider, "name", None) for provider in loaded] == ["racemem", "racemem"]
