"""LocalEnvironment.cleanup() lists the temp dir once, however many delegated-child snapshots it holds (t_57c86369).

Gateway shutdown 2026-12-07 22:31 was force-exited by the 50 s watchdog with its post-interrupt sweep inside
``cleanup()``: one ``glob`` per scoped snapshot path (1,489 on one session env), each re-reading a 56k-entry
temp dir. Measured on the Studio: 200 such globs = 18.2 s.
"""

from __future__ import annotations

import os

from terminal_backends.local import LocalEnvironment


def _bare_env(tmp_path, n_children: int) -> tuple[LocalEnvironment, set[str]]:
    env = object.__new__(LocalEnvironment)
    env._snapshot_path = str(tmp_path / "hermes-snap-abc.sh")
    env._cwd_file = str(tmp_path / "hermes-cwd-abc.txt")
    return env, {env._task_snapshot_path(f"sa-{i}") for i in range(n_children)}


def test_cleanup_lists_the_temp_dir_once_for_many_scoped_snapshots(tmp_path, monkeypatch):
    env, children = _bare_env(tmp_path, 1500)
    for p in (env._snapshot_path, env._cwd_file, *children):
        open(p, "w").close()
    stale = [env._snapshot_path + ".tmp.12345", sorted(children)[7] + ".tmp.Ab3dEf9hIj"]
    keep = [
        tmp_path / "hermes-snap-other.sh.tmp.1",          # another environment's leftover
        tmp_path / "hermes-snap-abc-zzz.sh.tmp.1",        # shares the parent prefix, not a path of this env
        tmp_path / "hermes-snap-abc.sh.tmpx",
        tmp_path / "unrelated.txt",
    ]
    for p in (*stale, *keep):
        open(p, "w").close()

    listings = []
    real_listdir, real_scandir = os.listdir, os.scandir
    monkeypatch.setattr(os, "listdir", lambda p=".": listings.append(p) or real_listdir(p))
    monkeypatch.setattr(os, "scandir", lambda p=".": listings.append(p) or real_scandir(p))

    env.cleanup()

    assert len(listings) == 1, f"{len(listings)} directory listings for one temp dir"
    assert not any(os.path.exists(p) for p in stale)
    assert not os.path.exists(env._snapshot_path) and not any(map(os.path.exists, children))
    assert all(p.exists() for p in keep)


def test_cleanup_survives_a_missing_temp_dir(tmp_path):
    env, _ = _bare_env(tmp_path / "gone", 3)
    env.cleanup()  # no raise
