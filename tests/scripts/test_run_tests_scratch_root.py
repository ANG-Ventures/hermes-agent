"""The runner's scratch root: a fleet worker's RAM temp area when it has room, else disk."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import run_tests_launch as launch, run_tests_parallel as runner

GIB = 1024**3
SHM = "/dev/shm"  # a tmpfs mount every Linux host has; stands in for the fleet's /wtmp

pytestmark = pytest.mark.platforms("linux")


def _room(monkeypatch: pytest.MonkeyPatch, free: float, total: float = 64 * GIB) -> None:
    def usage(path: str) -> SimpleNamespace:
        os.stat(path)  # a missing folder raises, as the real call does
        return SimpleNamespace(total=total, free=free)

    monkeypatch.setattr(launch.shutil, "disk_usage", usage)


@pytest.fixture
def disk_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Today's root, moved off the host's shared /var/tmp folder."""
    real_isdir = os.path.isdir
    monkeypatch.setattr(launch.os.path, "isdir", lambda p: str(p) != "/var/tmp" and real_isdir(p))  # no-tmp: ok — the probed root
    monkeypatch.setattr(launch.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(launch, "_GATE_RAM_DIR", "/nonexistent/t")  # this run may itself be one of test-gate's
    return tmp_path / f"hermes-pytest-{os.getuid()}"


@pytest.fixture
def worker_dir(disk_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A worker's folder on a real tmpfs with room, as TMPDIR."""
    made = Path(tempfile.mkdtemp(prefix="wt", dir=SHM))
    monkeypatch.setattr(launch, "_WORKER_RAM_MOUNT", SHM)
    monkeypatch.setenv("TMPDIR", str(made))
    _room(monkeypatch, free=32 * GIB)
    yield made
    shutil.rmtree(made, ignore_errors=True)


def test_a_test_files_temp_files_land_in_the_workers_ram_area(
    worker_dir: Path, disk_root: Path, tmp_path: Path,
) -> None:
    seen = tmp_path / "seen"
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import tempfile\nfrom pathlib import Path\n\n"
        "def test_paths(tmp_path):\n"
        f"    Path({str(seen)!r}).write_text(f'{{tmp_path}}\\n{{tempfile.mkdtemp()}}')\n",
        encoding="utf-8",
    )
    _file, rc, output, _summary, _wall = runner._run_one_file(
        probe, ["-q", "-p", "no:cacheprovider"], Path(runner.__file__).parents[1], file_timeout=60)

    assert rc == 0, output
    paths = [Path(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert len(paths) == 2
    assert all(p.is_relative_to(worker_dir / "hermes-pytest") for p in paths), paths
    assert list((worker_dir / "hermes-pytest").iterdir()) == []  # the attempt's root is gone
    assert not disk_root.exists()


@pytest.fixture
def gate_dir(worker_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """test-gate's folder: TMPDIR is that one folder, directly under a tmpfs; the worker mount is elsewhere."""
    monkeypatch.setattr(launch, "_WORKER_RAM_MOUNT", "/wtmp")
    monkeypatch.setattr(launch, "_GATE_RAM_DIR", str(worker_dir))
    return worker_dir


@pytest.mark.parametrize("inside", ["", "hermes-pytest/r-outer"])
def test_a_run_shipped_by_test_gate_uses_its_ram_folder(gate_dir: Path, monkeypatch, inside) -> None:
    monkeypatch.setenv("TMPDIR", str(gate_dir / inside))
    assert launch.runner_scratch_root() == str(gate_dir / "hermes-pytest")


def test_another_folder_beside_test_gates_uses_disk(gate_dir: Path, disk_root: Path, monkeypatch) -> None:
    monkeypatch.setenv("TMPDIR", f"{gate_dir}-other")
    assert launch.runner_scratch_root() == str(disk_root)


def test_a_gate_folder_on_the_drive_uses_the_disk_root(gate_dir: Path, disk_root: Path, monkeypatch) -> None:
    monkeypatch.setattr(launch, "_is_tmpfs_mount", lambda mount: False)
    assert launch.runner_scratch_root() == str(disk_root)


def test_a_nested_runner_shares_the_root_instead_of_stacking(worker_dir: Path, monkeypatch) -> None:
    nested = worker_dir / "hermes-pytest" / "r-outer"
    nested.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(nested))
    assert launch.runner_scratch_root() == str(worker_dir / "hermes-pytest")


@pytest.mark.parametrize(
    ("free", "total", "ram"),
    [
        (8 * GIB, 23 * GIB, True),
        (8 * GIB - 1, 23 * GIB, False),  # over a quarter free, under 8 GiB
        (16 * GIB, 64 * GIB, True),
        (16 * GIB - 1, 64 * GIB, False),  # over 8 GiB free, under a quarter
    ],
)
def test_too_little_room_uses_disk(worker_dir, disk_root, monkeypatch, free, total, ram) -> None:
    _room(monkeypatch, free, total)
    assert launch.runner_scratch_root() == str(worker_dir / "hermes-pytest" if ram else disk_root)


@pytest.mark.parametrize("tmpdir", ["", SHM, f"{SHM}-other/ab12", f"{SHM}/../ab12", f"{SHM}/swept-away-worker"])
def test_a_tmpdir_that_is_no_worker_folder_uses_disk(worker_dir, disk_root, monkeypatch, tmpdir) -> None:
    monkeypatch.setenv("TMPDIR", tmpdir)
    assert launch.runner_scratch_root() == str(disk_root)


def test_a_worker_area_that_is_not_tmpfs_uses_disk(disk_root, tmp_path, monkeypatch) -> None:
    folder = tmp_path / "area" / "ab12"
    folder.mkdir(parents=True)
    monkeypatch.setattr(launch, "_WORKER_RAM_MOUNT", str(folder.parent))
    monkeypatch.setenv("TMPDIR", str(folder))
    _room(monkeypatch, free=32 * GIB)
    assert launch.runner_scratch_root() == str(disk_root)


def test_the_sweep_takes_a_killed_runs_root_and_nothing_else_of_the_workers(worker_dir: Path) -> None:
    root = Path(launch.runner_scratch_root())
    killed, live, foreign = root / "r-killed", root / "r-live", worker_dir / "clone"
    two_days_ago = time.time() - 2 * 86400
    for folder in (killed, live, foreign):
        folder.mkdir()
    for old in (killed, foreign):
        os.utime(old, (two_days_ago, two_days_ago))

    runner._sweep_killed_run_roots(str(root))

    assert not killed.exists()
    assert live.is_dir() and foreign.is_dir()


def test_a_temp_root_with_an_unreadable_directory_is_removed(tmp_path: Path) -> None:
    """A test run under umask 0o777 leaves one; its cleanup raised, and the whole file read as crashed."""
    locked = tmp_path / "root" / "pytest" / "locked"
    locked.mkdir(parents=True)
    (locked / "file").write_text("x")
    locked.chmod(0)
    runner._rmtree_force(str(tmp_path / "root"))
    assert not (tmp_path / "root").exists()
