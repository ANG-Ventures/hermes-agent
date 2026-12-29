"""Processes share one frozen copy per provider-plugin version, and none can lose or change another's (t_23b7c3c2)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from providers import plugin_reload, shared_snapshots, snapshot_files
from tests.fixtures.child_env import hermes_child_env

pytestmark = pytest.mark.platforms("posix")  # needs a shared flock; elsewhere each process keeps a private copy

_REPO = Path(__file__).resolve().parents[2]
_CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    from providers import get_provider_profile
    module = sys.modules[type(get_provider_profile("demo")).__module__]
    print(module.__file__, flush=True)
    sys.stdin.readline()
    from importlib import import_module
    print(import_module(module.__name__ + ".late").VALUE, (__import__("pathlib").Path(module.__file__).parent / "data.txt").read_text())
""")


def _write(plugin: Path, version: str) -> None:
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.yaml").write_text("name: demo\nkind: model-provider\n")
    (plugin / "__init__.py").write_text(textwrap.dedent("""
        from providers import register_provider
        from providers.base import ProviderProfile
        class Demo(ProviderProfile):
            pass
        register_provider(Demo(name="demo", base_url="process://demo", auth_type="external_process"))
    """))
    (plugin / "late.py").write_text(f"VALUE = {version!r}\n")
    (plugin / "data.txt").write_text(version)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _write(home / "plugins" / "model-providers" / "demo", "v1")
    (home / "plugins" / "model-providers" / "_helper.py").write_text("")
    (home / "config.yaml").write_text("plugins:\n  isolation: in-process\n")
    held, pinned = dict(shared_snapshots._held), dict(shared_snapshots._pinned)
    yield home
    for root in shared_snapshots._held.keys() - held.keys():
        os.close(shared_snapshots._held.pop(root))
    for folder in shared_snapshots._pinned.keys() - pinned.keys():
        del shared_snapshots._pinned[folder]


def _start(home: Path) -> tuple[subprocess.Popen, str]:
    env = hermes_child_env(("PATH", "PYTHONPATH"), HOME=str(home), HERMES_HOME=str(home))
    process = subprocess.Popen([sys.executable, "-c", _CHILD, str(_REPO)], cwd=_REPO, env=env, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    return process, process.stdout.readline().strip()


def _finish(process: subprocess.Popen) -> str:
    out, _ = process.communicate("\n", timeout=60)
    assert process.returncode == 0
    return out.strip()


def _snapshot_files(home: Path) -> set[Path]:
    return {p for p in (home / "runtime" / "provider-plugins").rglob("*") if "__pycache__" not in p.parts}


def test_a_second_process_adds_no_files_and_the_first_ones_exit_takes_none(home):
    first, first_copy = _start(home)
    files = _snapshot_files(home)
    second, second_copy = _start(home)

    assert second_copy == first_copy and _snapshot_files(home) == files
    assert _finish(first) == "v1 v1"
    assert _snapshot_files(home) == files
    assert _finish(second) == "v1 v1"  # a file it had not imported yet


def test_an_update_goes_to_a_new_copy_and_a_running_process_stays_on_the_old_one(home):
    running, old_copy = _start(home)
    plugin = home / "plugins" / "model-providers" / "demo"
    (plugin / "data.txt").write_text("v2")  # a data file alone: the module fingerprint does not see it
    fresh, new_copy = _start(home)

    assert new_copy != old_copy
    assert _finish(fresh) == "v1 v2"
    _write(plugin, "v3")
    assert _finish(running) == "v1 v1"


def test_an_edit_behind_a_linked_folder_goes_to_a_new_copy(home):
    extras = home / "extras"
    extras.mkdir()
    (extras / "feature.py").write_text("VALUE = 1\n")
    (home / "plugins" / "model-providers" / "demo" / "extras").symlink_to(extras, target_is_directory=True)
    old = _copy(home)
    (extras / "feature.py").write_text("VALUE = 22\n")

    new = _copy(home)

    assert (old / "extras" / "feature.py").read_text() == "VALUE = 1\n"
    assert (new / "extras" / "feature.py").read_text() == "VALUE = 22\n"


def test_a_root_that_could_not_be_made_leaves_no_open_lock_file(home, monkeypatch):
    opened = []
    real = shared_snapshots._hold_file
    monkeypatch.setattr(shared_snapshots, "_hold_file", lambda *a, **kw: opened.append(real(*a, **kw)) or opened[-1])

    def fail(*_args):
        raise OSError("disk full")
    monkeypatch.setattr(shared_snapshots, "copy_siblings", fail)

    assert _copy(home) is None
    fds = [fd for fd in opened if fd is not None]
    assert fds
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


def _copy(home: Path) -> Path | None:
    return shared_snapshots.shared_snapshot(home / "plugins" / "model-providers" / "demo")


def _root_of(copy: Path) -> Path:
    return copy.parents[2]


def test_a_sweep_takes_only_roots_that_are_both_idle_and_unheld(home):
    held = _root_of(_copy(home))
    parent = held.parent
    idle, recent = parent / "tree-idle", parent / "tree-recent"
    for root in (idle, recent):
        root.mkdir()
        (root / snapshot_files.OWNER_LOCK).write_text("")
    long_ago = time.time() - 2 * shared_snapshots.IDLE_SECONDS
    for root in (idle, held):
        os.utime(root / snapshot_files.OWNER_LOCK, (long_ago, long_ago))

    shared_snapshots._reclaim(parent)

    assert held.is_dir() and recent.is_dir() and not idle.exists()


def test_a_root_a_sweep_is_taking_is_not_used(home):
    from pm.filesystem import lock_path

    root = _root_of(_copy(home))
    os.close(shared_snapshots._held.pop(root))
    shared_snapshots._pinned.clear()
    sweeping = lock_path(root / snapshot_files.OWNER_LOCK, timeout=0)
    try:
        assert _copy(home) is None  # the caller makes its private copy
    finally:
        os.close(sweeping)
    assert _root_of(_copy(home)) == root


def test_a_tree_that_changes_while_it_is_copied_is_not_published(home, monkeypatch):
    plugin = home / "plugins" / "model-providers" / "demo"
    real = shared_snapshots.shutil.copytree

    def copy_during_update(src, dst, *args, **kw):
        result = real(src, dst, *args, **kw)
        if Path(src) == plugin.resolve():
            (plugin / "late.py").write_text("VALUE = 'newer'\n")
        return result
    monkeypatch.setattr(shared_snapshots.shutil, "copytree", copy_during_update)
    assert _copy(home) is None
    monkeypatch.setattr(shared_snapshots.shutil, "copytree", real)

    copy = _copy(home)
    assert (copy / "late.py").read_text() == "VALUE = 'newer'\n"
    assert {p.name for p in copy.parents[1].iterdir()} == {"shared", copy.parent.name}


def test_without_a_shared_copy_the_process_uses_its_own(home, monkeypatch):
    released = []
    monkeypatch.setattr(plugin_reload, "_snapshot_root", None)
    monkeypatch.setattr(plugin_reload.atexit, "register", lambda fn, *args: released.append((fn, args)))
    copy = _copy(home)
    (copy / "__init__.py").unlink()  # someone cleaned inside the folder

    private = plugin_reload._snapshot(home / "plugins" / "model-providers" / "demo", "demo_module")

    assert private != copy and (private / "__init__.py").is_file()
    for fn, args in released:
        fn(*args)
