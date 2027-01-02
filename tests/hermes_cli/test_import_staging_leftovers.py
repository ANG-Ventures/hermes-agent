"""A killed ``hermes import`` leaves nothing that stays: what it staged is removed by the next import, and no
later copy of the home carries it.

An import stages each database beside its place before it puts it in, so a kill there leaves a full copy of the
database in the home. Nothing removed it, and every later full backup carried it. The staging now has one name
pattern (``home_data_layout.is_import_staging``); the next import and ``hermes doctor --fix`` remove the plain
files of that name a dead run left, under the reservation a running import holds, and backups, snapshots and
exports leave them out. A folder or a link of that name is nobody's staging: kept, and named. Every import here is
the real CLI in a process of its own, killed with SIGKILL.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from hermes_cli.backup_leased_staging import import_staging_leftovers, sweep_import_staging
from hermes_cli.home_data_layout import is_import_staging

pytestmark = pytest.mark.platforms("posix")  # SIGKILL

_REPO = Path(__file__).resolve().parents[2]
_KILL = "os.kill(os.getpid(), signal.SIGKILL)"

# Runs the CLI with one function of the import replaced by a kill at the named moment.
_CLI = """
import contextlib, os, signal, sys, types
from hermes_cli import backup_restore as b
{hook}
import hermes_cli.main as m
sys.argv = ['hermes', *sys.argv[1:]]
raise SystemExit(m.main())
"""

_SEED = """
import os
from pathlib import Path
import persistence_assembly as sa
from tests.fixtures.storage_seed import seed_messages, seed_session
home = Path(os.environ['HERMES_HOME']); home.mkdir(parents=True, exist_ok=True)
(home / 'config.yaml').write_text('model:\\n  default: m\\n')
store = sa.open_persistence(sa.profile_scope(home=home))
seed_session(store, 'one', 'telegram')
seed_messages(store, 'one', *[{'role': 'user', 'content': f'one#{i}'} for i in range(40)])
sa.close_all_stores()
"""

# Where the import is killed -> the replacement that kills it there. Each leaves a staged copy of state.db.
_KILL_POINTS = {
    "staging file made, nothing in it yet": f"""
real = b.tempfile.mkstemp
def mkstemp(**kw):
    made = real(**kw)
    if kw.get('suffix') == '.dbimport' and '.state.db.' in made[1]:
        {_KILL}
    return made
b.tempfile = types.SimpleNamespace(**{{**vars(b.tempfile), 'mkstemp': mkstemp}})
""",
    "half of the member written": f"""
real = b.shutil.copyfileobj
def copy(src, dst, *rest):
    if str(getattr(src, 'name', '')).endswith('state.db'):
        dst.write(src.read(4096)); dst.flush(); {_KILL}
    return real(src, dst, *rest)
b.shutil = types.SimpleNamespace(**{{**vars(b.shutil), 'copyfileobj': copy}})
""",
    "member staged, before it is put in": f"b._safe_restore_db = lambda staged, target: {_KILL}",
    "put in, before the staging is removed": f"""
real = b._safe_restore_db
b._safe_restore_db = lambda staged, target: (real(staged, target), {_KILL})
""",
    "home has no state.db, before the staged one is published": f"""
real = b.atomic_replace
def replace(staged, target):
    if str(target).endswith('state.db'):
        {_KILL}
    return real(staged, target)
b.atomic_replace = replace
""",
}


def _cli(home: Path, *argv: str, hook: str = "") -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home.parent), "HERMES_HOME": str(home)}
    return subprocess.run([sys.executable, "-c", _CLI.format(hook=hook), *argv], cwd=_REPO, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)


def _leftovers(home: Path) -> list[str]:
    return sorted(str(path.relative_to(home)) for path in home.rglob("*") if is_import_staging(path.name))


@pytest.fixture(scope="module")
def backed_up_home(tmp_path_factory):
    """A home with a real ``state.db`` and a full backup of it."""
    root = tmp_path_factory.mktemp("import-leftovers")
    home = root / ".hermes"
    env = {**os.environ, "HOME": str(root), "HERMES_HOME": str(home)}
    subprocess.run([sys.executable, "-c", _SEED], cwd=_REPO, env=env, check=True, timeout=180)
    archive = root / "backup.zip"
    made = _cli(home, "backup", "-o", str(archive))
    assert made.returncode == 0 and archive.is_file(), made.stdout + made.stderr
    return home, archive


@pytest.mark.parametrize("moment", list(_KILL_POINTS))
def test_killed_import_leaves_nothing_after_the_next_import_and_no_copy_carries_it(backed_up_home, tmp_path, moment):
    home, archive = backed_up_home
    if moment.startswith("home has no state.db"):
        for side in ("", "-wal", "-shm"):
            (home / f"state.db{side}").unlink(missing_ok=True)

    killed = _cli(home, "import", str(archive), "--force", hook=_KILL_POINTS[moment])
    assert killed.returncode == -signal.SIGKILL, killed.stdout + killed.stderr
    assert _leftovers(home), "the kill left no staging: this moment shows nothing"

    # Before any import removed it: no copy of the home carries what the kill left.
    carried = _cli(home, "backup", "-o", str(tmp_path / "with-leftover.zip"))
    assert carried.returncode == 0, carried.stdout + carried.stderr
    with zipfile.ZipFile(tmp_path / "with-leftover.zip") as zf:
        assert not [name for name in zf.namelist() if "dbimport" in name]

    again = _cli(home, "import", str(archive), "--force")
    assert again.returncode == 0, again.stdout + again.stderr
    assert _leftovers(home) == []
    with closing(sqlite3.connect(home / "state.db")) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 40

    after = _cli(home, "backup", "-o", str(tmp_path / "after.zip"))
    quick = _cli(home, "backup", "--quick")
    assert after.returncode == 0 and quick.returncode == 0, after.stderr + quick.stderr
    with zipfile.ZipFile(archive) as first, zipfile.ZipFile(tmp_path / "after.zip") as last:
        assert not [name for name in last.namelist() if "dbimport" in name]
        assert {n for n in last.namelist() if n.endswith(".db")} == {n for n in first.namelist() if n.endswith(".db")}
    assert not [path for path in (home / "state-snapshots").rglob("*") if "dbimport" in path.name]


_HOLD = """
import sys
from pathlib import Path
from gateway.runtime_ownership import exclusive_maintenance
with exclusive_maintenance([Path(sys.argv[1])]):
    print('held', flush=True)
    sys.stdin.read()
"""


def _doctor(home: Path, monkeypatch, fix: bool):
    import hermes_cli.doctor as doctor
    from hermes_cli.doctor_state import _check_import_leftovers

    monkeypatch.setattr(doctor, "HERMES_HOME", home)
    return _check_import_leftovers(fix)


def test_doctor_leaves_the_staging_of_a_running_import_and_removes_it_once_that_import_is_gone(tmp_path, monkeypatch):
    """The reservation every import holds while it stages in a folder, not a name or an age, says a file is dead."""
    staged = tmp_path / ".state.db.w40_e_nq.dbimport"
    staged.write_bytes(b"a full copy")
    os.utime(staged, (0, 0))  # as old as can be
    env = {**os.environ, "HOME": str(tmp_path.parent), "HERMES_HOME": str(tmp_path)}
    importing = subprocess.Popen([sys.executable, "-c", _HOLD, str(tmp_path)], cwd=_REPO, env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert importing.stdout.readline().strip() == "held"
        kept = _doctor(tmp_path, monkeypatch, fix=True)
        assert kept.fixed == 0 and kept.issues and staged.is_file()
    finally:
        importing.kill()
        importing.wait()
    assert _doctor(tmp_path, monkeypatch, fix=True).fixed == 1 and not staged.exists()


@pytest.mark.parametrize("name", [
    ".notes.dbimport",                    # Prism 3d1c37da236b, 5b79e32e5bb1: no random part
    ".state.db.abcd1234.dbimport",        # the exact name, but a folder
])
def test_a_folder_named_like_staging_is_kept_whole_named_and_backed_up(tmp_path, monkeypatch, name):
    from hermes_cli.backup import _should_exclude

    folder = tmp_path / name
    folder.mkdir()
    (folder / "notes.txt").write_text("mine")
    os.utime(folder / "notes.txt", (0, 0))
    os.utime(folder, (0, 0))

    assert sweep_import_staging(tmp_path) == []
    fixed = _doctor(tmp_path, monkeypatch, fix=True)
    assert fixed.fixed == 0 and (folder / "notes.txt").read_text() == "mine"
    assert not _should_exclude(Path(name) / "notes.txt")


def test_only_a_plain_file_of_the_exact_name_directly_in_the_folder_is_removed(tmp_path):
    exact = tmp_path / ".state.db.w40_e_nq.dbimport"
    kept = [tmp_path / ".notes.dbimport", tmp_path / ".state.db.dbimport", tmp_path / ".state.db.TOOLONG99.dbimport",
            tmp_path / "state.db.w40_e_nq.dbimport", tmp_path / "deeper" / exact.name]
    (tmp_path / "deeper").mkdir()
    elsewhere = tmp_path / "deeper" / "elsewhere.db"
    for path in (exact, tmp_path / (exact.name + "-shm"), *kept, elsewhere):
        path.write_bytes(b"x")
    link = tmp_path / ".kanban.db.abcd1234.dbimport"
    link.symlink_to(elsewhere)
    through_link = tmp_path / "linked"
    through_link.symlink_to(tmp_path / "deeper", target_is_directory=True)

    assert import_staging_leftovers(tmp_path) == ([exact, tmp_path / (exact.name + "-shm")], [link])
    assert sweep_import_staging(through_link) == [] and (tmp_path / "deeper" / exact.name).is_file()
    assert sweep_import_staging(tmp_path) == [exact, tmp_path / (exact.name + "-shm")]
    assert all(path.is_file() for path in kept) and link.is_symlink() and elsewhere.read_bytes() == b"x"


def test_profile_export_leaves_out_what_a_killed_import_left(tmp_path, monkeypatch):
    from hermes_cli.profiles import export_profile

    profile_dir = tmp_path / "profiles" / "coder"
    profile_dir.mkdir(parents=True)
    (profile_dir / "config.yaml").write_text("model:\n  default: m\n")
    with closing(sqlite3.connect(profile_dir / ".state.db.abcd1234.dbimport")) as db:
        db.execute("CREATE TABLE t (v)")
        db.commit()
    monkeypatch.setattr("hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: profile_dir)
    monkeypatch.setattr("hermes_cli.profiles.validate_profile_name", lambda name: None)

    with tarfile.open(export_profile("coder", str(tmp_path / "export.tar.gz"))) as tar:
        names = tar.getnames()
    assert "coder/config.yaml" in names
    assert not [name for name in names if "dbimport" in name]


def test_doctor_names_a_leftover_and_removes_it_only_with_fix(tmp_path, monkeypatch):
    left = tmp_path / "cron" / ".runtime_state.db.abcd1234.dbimport"
    left.parent.mkdir()
    left.write_bytes(b"a full copy")

    named = _doctor(tmp_path, monkeypatch, fix=False)
    assert named.issues and named.fixed == 0 and left.is_file()
    fixed = _doctor(tmp_path, monkeypatch, fix=True)
    assert fixed.fixed == 1 and not fixed.issues and not left.exists()
    assert not _doctor(tmp_path, monkeypatch, fix=False).issues


def test_quick_snapshot_leaves_out_what_a_killed_import_left_beside_a_board(tmp_path):
    """Prism e6e21edd3dec: the quick snapshot walks the boards with a filter of its own, and took the full copy."""
    home = tmp_path / ".hermes"
    board = home / "kanban" / "boards" / "work"
    board.mkdir(parents=True)
    for name in ("kanban.db", ".kanban.db.abcd1234.dbimport"):
        with closing(sqlite3.connect(board / name)) as db:
            db.execute("CREATE TABLE t (v)")
            db.commit()

    quick = _cli(home, "backup", "--quick")
    assert quick.returncode == 0, quick.stdout + quick.stderr
    taken = sorted(path.name for path in (home / "state-snapshots").rglob("*kanban.db*"))
    assert taken == ["kanban.db"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes from any folder")
def test_doctor_gives_the_real_reason_when_a_leftover_could_not_be_removed(tmp_path, monkeypatch, capsys):
    """Prism ea3bf7a411ca: every leftover that stayed was put down to a home in use."""
    left = tmp_path / "cron" / ".runtime_state.db.abcd1234.dbimport"
    left.parent.mkdir()
    left.write_bytes(b"a full copy")
    _doctor(tmp_path, monkeypatch, fix=False)
    from gateway.runtime_ownership import exclusive_maintenance
    with exclusive_maintenance([left.parent]):
        pass  # its lock file is there, as in any folder an import staged in
    left.parent.chmod(0o500)
    capsys.readouterr()
    try:
        found = _doctor(tmp_path, monkeypatch, fix=True)
    finally:
        left.parent.chmod(0o700)
    out = capsys.readouterr().out + "".join(found.issues)
    assert "Permission denied" in out and left.name in out
    assert "in use" not in out and "stop the gateway" not in out
    assert found.fixed == 0 and left.is_file()


def test_doctor_lists_the_folder_a_killed_import_staged_a_new_board_in_and_removes_nothing(tmp_path, monkeypatch, capsys):
    """An import stages a board the home does not have yet in a folder of its own; a kill leaves it."""
    source = tmp_path / "source" / ".hermes"
    (source / "kanban" / "boards" / "work").mkdir(parents=True)
    (source / "config.yaml").write_text("model:\n  default: m\n")
    with closing(sqlite3.connect(source / "kanban" / "boards" / "work" / "kanban.db")) as db:
        db.execute("CREATE TABLE t (v)")
        db.commit()
    archive = tmp_path / "board.zip"
    made = _cli(source, "backup", "-o", str(archive))
    assert made.returncode == 0, made.stdout + made.stderr
    home = tmp_path / "target" / ".hermes"
    home.mkdir(parents=True)
    killed = _cli(home, "import", str(archive), "--force", hook=f"""
real = b.atomic_replace
def replace(staged, target):
    if str(target).endswith('/work/kanban.db'):  # the last step: the staged copy is whole
        {_KILL}
    return real(staged, target)
b.atomic_replace = replace
""")
    assert killed.returncode == -signal.SIGKILL, killed.stdout + killed.stderr
    folder, = (home / "kanban" / "boards" / "work").glob(".kanban.db.*")
    stamp = folder.stat().st_mtime - 72 * 3600
    os.utime(folder, (stamp, stamp))
    (home / ".notes.db.d").mkdir()  # not the name of a staging folder

    for fix in (False, True):
        capsys.readouterr()
        assert _doctor(home, monkeypatch, fix=fix).fixed == 0
        out = capsys.readouterr().out
        assert f"{folder.relative_to(home)}/" in out and "3 day(s)" in out and ".notes.db.d" not in out
        assert (folder / "kanban.db").is_file()


def test_doctor_does_not_name_a_staging_folder_that_lies_behind_a_link(tmp_path, monkeypatch, capsys):
    """Prism da7469c80376: it is not in this home, and the message says to delete it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (tmp_path / "elsewhere" / ".jobs.db.abcd1234").mkdir(parents=True)
    (home / "cron").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    _doctor(home, monkeypatch, fix=False)
    assert ".jobs.db.abcd1234" not in capsys.readouterr().out
