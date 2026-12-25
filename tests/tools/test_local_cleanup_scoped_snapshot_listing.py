"""LocalEnvironment.cleanup() never walks the temp dir inside this process (t_57c86369, t_ea52c190).

Gateway shutdown 2026-12-07 22:31 was force-exited by the 50 s watchdog with its post-interrupt sweep inside
``cleanup()``: one ``glob`` per scoped snapshot path (1,489 on one session env), each re-reading a 56k-entry
temp dir. Measured on the Studio: 200 such globs = 18.2 s. Four shutdowns of 2026-12-24 ended the same way with one
listing per environment: ``os.listdir`` hands the GIL over at every entry, so 44k entries take 17 ms in an idle process
and 28 s beside four CPU-bound threads (macOS, Python 3.11.15).
"""

from __future__ import annotations

import os
import subprocess

import pytest

from terminal_backends.local import LocalEnvironment, _names_starting_with


def _bare_env(tmp_path, n_children: int) -> tuple[LocalEnvironment, set[str]]:
    env = object.__new__(LocalEnvironment)
    env._snapshot_path = str(tmp_path / "hermes-snap-abc.sh")
    env._cwd_file = str(tmp_path / "hermes-cwd-abc.txt")
    return env, {env._task_snapshot_path(f"sa-{i}") for i in range(n_children)}


@pytest.mark.platforms("posix")
def test_cleanup_removes_its_leftovers_without_walking_the_temp_dir_in_process(tmp_path, monkeypatch):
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

    assert not listings, f"walked the temp dir in this process: {listings}"
    assert not any(os.path.exists(p) for p in stale)
    assert not os.path.exists(env._snapshot_path) and not any(map(os.path.exists, children))
    assert all(p.exists() for p in keep)


def test_cleanup_survives_a_missing_temp_dir(tmp_path):
    env, _ = _bare_env(tmp_path / "gone", 3)
    env.cleanup()  # no raise


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("failure, reason", [
    (OSError("no shell"), "no shell"),
    (subprocess.TimeoutExpired("sh", 2), "timed out after 2 seconds"),
    (subprocess.CompletedProcess("sh", 3, stdout=b"", stderr=b"glob failed"), "exited 3: glob failed"),
])
def test_a_failed_listing_is_logged_once_with_folder_and_reason(tmp_path, monkeypatch, caplog, failure, reason):
    """t_b3762cd4: it returned no names and no log line, so leftovers piled up unseen.

    Patched at ``run_nofork``: a plain ``subprocess.run`` here forks the whole gateway on macOS (t_2530efed)."""
    def run(*_args, **_kwargs):
        if isinstance(failure, BaseException):
            raise failure
        return failure

    monkeypatch.setattr("terminal_backends.local.run_nofork", run)
    assert _names_starting_with(str(tmp_path), "hermes-snap-abc") == []
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert str(tmp_path) in record.getMessage() and reason in record.getMessage()
