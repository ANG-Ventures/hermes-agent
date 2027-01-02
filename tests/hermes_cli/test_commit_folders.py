"""Sub-agent units and worker stubs start from a folder that holds one commit (t_7112edac).

The rig is the board host's: a checkout whose ``venv`` is a link to a release, and real child processes started with the
argv and environment the dispatcher gives them. Each waits, the checkout moves, and then it loads a module late.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import psutil
import pytest

from tests.waiting import wait_until
from tools import delegate_detached
from hermes_cli import commit_folders as cf
from hermes_cli import kanban_db_dispatch as kbd

pytestmark = pytest.mark.platforms("posix")
REPO = Path(__file__).resolve().parents[2]
STUB, NATIVE = kbd._STUB_MODULES
_SPAWN_CHILD = delegate_detached.spawn_child        # the real one: conftest replaces it for every test
# Where each child's own code runs the probe: after its real start, the stub's own import pin included.
PROBED = {
    "tools/delegation_unit_worker.py": "def cmd_delegation_unit(args) -> int:\n",
    "tools/delegate_detached.py": "def _child_main(job_dir: Path, *, code_moved: Optional[str] = None) -> int:\n",
    "hermes_cli/kanban_loop_stub.py": "    from agent.delegation_context import claim_kanban_worker_authority\n",
    "hermes_cli/kanban_native_worker.py": "def main() -> int:\n",
}
PROBE = """
import os, sys, time
from pathlib import Path

def run():
    told = Path(os.environ["T_PROBE"])
    (told / "ready").touch()
    while not (told / "go").exists():
        time.sleep(0.05)
    import probe_late
    try:
        import packaging
        package = packaging.__file__
    except ImportError as exc:
        package = str(exc)
    data = Path(__file__).with_name("probe_data.txt").read_text()
    (told / "out").write_text("\\n".join([probe_late.COMMIT, data, sys.prefix, package]))
    os._exit(0)
"""


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                          capture_output=True, text=True, timeout=120).stdout.strip()


def _says(tree: Path, commit: str) -> None:
    (tree / "probe_late.py").write_text(f"COMMIT = {commit!r}\n", encoding="utf-8")
    (tree / "probe_data.txt").write_text(commit, encoding="utf-8")


@pytest.fixture(scope="module")
def checkout(tmp_path_factory):
    """The product's files on commit A, and a branch ``next`` on which the late module and a data file say B."""
    tree = tmp_path_factory.mktemp("install") / "hermes-agent"
    left_out = [f":!{d}/" for d in (*cf.LEAVE_OUT, "apps", "docs", "web", "ui-tui", "optional-skills", "plugin-catalog")]
    names = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "-co", "--exclude-standard", "--", *left_out],
                           check=True, capture_output=True, timeout=60).stdout.decode().split("\0")
    for name in filter(None, names):
        if (REPO / name).is_file():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, tree / name)
    for name, site in PROBED.items():
        text = (tree / name).read_text(encoding="utf-8")
        assert text.count(site) == 1, name
        (tree / name).write_text(text.replace(site, site + "    import probe_run; probe_run.run()\n"), encoding="utf-8")
    (tree / "probe_run.py").write_text(PROBE, encoding="utf-8")
    _says(tree, "A")
    _git(tree, "init", "-q", "-b", "main")
    _git(tree, "add", "-Af")
    _git(tree, "commit", "-qm", "A")
    _git(tree, "checkout", "-qb", "next")
    _says(tree, "B")
    _git(tree, "commit", "-qam", "B")
    _git(tree, "checkout", "-q", "main")
    return tree, _git(tree, "rev-parse", "main")


@pytest.fixture(autouse=True)
def _only_this_tests_processes(monkeypatch):
    """A test host runs other suites, and one of their processes that cannot be read would keep every folder here."""
    monkeypatch.setattr(psutil, "process_iter", lambda *_: [psutil.Process(), *psutil.Process().children(recursive=True)])


@pytest.fixture
def install(checkout, tmp_path, monkeypatch):
    """The checkout on commit A, this process as its gateway, and the switch on."""
    tree, commit = checkout
    _git(tree, "checkout", "-q", "-B", "main", commit)
    site = Path(sysconfig.get_path("purelib"))
    release = tree.parent / "venv.rel-a"
    if not release.exists():
        base = Path(sys._base_executable)
        (release / "bin").mkdir(parents=True)
        (release / "bin" / "python").symlink_to(base)
        (release / "pyvenv.cfg").write_text(f"home = {base.parent}\ninclude-system-site-packages = false\n")
        (release / "lib" / site.parent.name).mkdir(parents=True)
        (release / "lib" / site.parent.name / "site-packages").symlink_to(site)
    link = tree / "venv"
    link.unlink(missing_ok=True)
    link.symlink_to(release)
    monkeypatch.setattr(sys, "executable", str(link / "bin" / "python"))
    monkeypatch.setattr(sys, "prefix", str(link))
    monkeypatch.setattr(cf, "project_root_str", lambda: str(tree))
    monkeypatch.setattr(kbd, "project_root_str", lambda: str(tree))
    monkeypatch.setattr(delegate_detached, "_RUNTIME_ROOT", tree)
    monkeypatch.setattr(cf, "_BUILDS", {})
    monkeypatch.setattr(cf, "WAIT_SECONDS", 120.0)       # a test host may be slow; the limit has its own test
    monkeypatch.setattr(cf, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(cf, "_compile", lambda checkout: None)
    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text("commit_folders:\n  enabled: true\n", encoding="utf-8")
    return tree, commit, home


@pytest.fixture
def recorded(install):
    """PM recorded another environment for this checkout, as on the board host: what a process without the gateway's
    ``HERMES_CHECKOUT_VENV`` is told. The checkout's own venv carries its builder's note."""
    from pm.environments import committed_venv, own_install_state_dir, site_packages

    tree, commit, _ = install
    state = own_install_state_dir(tree)
    other = state / "environments" / "e1" / "venv"
    site_packages(other).mkdir(parents=True)
    (other / "pyvenv.cfg").touch()
    (state / "facts.json").write_text(json.dumps({"packages": {"venv": {"environment": str(other)}}}), encoding="utf-8")
    assert committed_venv(tree) == other.resolve()
    note = tree.parent / "venv.rel-a" / ".uv-lock-blob"
    note.write_text(_git(tree, "rev-parse", f"{commit}:uv.lock") + "\n", encoding="utf-8")
    yield site_packages(other)
    note.unlink(missing_ok=True)


def _child(module, *args):
    return [sys.executable, "-P", "-m", module, *args], {
        **{k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, "PYTHONPATH": cf.project_root_str()}


def _moved(tree: Path) -> None:
    """A deploy: HEAD and its files, and the venv link, which then names a release without packages."""
    _git(tree, "merge", "-q", "--ff-only", "next")
    (tree / "venv").unlink()
    (tree / "venv").symlink_to(tree.parent / "venv.rel-b")


def _after_a_deploy(tree, told, start):
    """What the started child loads once the checkout has moved under it."""
    log = told / "child.log"
    with open(log, "wb") as sink:
        child = start(sink)
    try:
        wait_until(lambda: (told / "ready").exists() or child.poll() is not None, timeout=150)
        assert (told / "ready").exists(), log.read_text(encoding="utf-8", errors="replace")[-3000:]
        _moved(tree)
        (told / "go").touch()
        wait_until(lambda: child.poll() is not None, timeout=60)
    finally:
        if child.poll() is None:
            psutil.Process(child.pid).kill()
            child.wait()
    assert (told / "out").exists(), log.read_text(encoding="utf-8", errors="replace")[-3000:]
    return (told / "out").read_text(encoding="utf-8").split("\n")


@pytest.mark.slow_test(300, reason="a real child starts on a copy of the product's files")
@pytest.mark.parametrize("module, args", [
    ("hermes_cli.main", ["-p", "default", "delegation-unit"]), (STUB, ["-p", "default"]), (NATIVE, [])],
    ids=["unit", "loop-stub", "native-stub"])
def test_a_child_that_runs_when_the_checkout_moves_loads_its_own_commit(install, tmp_path, monkeypatch, module, args):
    tree, commit, home = install
    monkeypatch.setenv("HERMES_CHECKOUT_VENV", str(tree / "venv"))      # the gateway's service file sets it
    monkeypatch.setenv("T_PROBE", str(tmp_path))
    argv, env = _child(module, *args)
    kbd._propagate_module_import_root(argv, env)
    late, data, prefix, package = _after_a_deploy(
        tree, tmp_path, lambda sink: subprocess.Popen(argv, env=env, stdout=sink, stderr=sink, cwd=tmp_path))
    assert (late, data) == ("A", "A")
    release = str(tree.parent / "venv.rel-a")
    assert prefix == release and package.startswith(release), "packages come from the venv by its real path"
    folder = home.resolve() / "runtime" / "hermes-agent-commits" / f"gen-{commit[:12]}" / "checkout"
    assert env["PYTHONPATH"] == str(folder) and not (folder / "tests").exists()


@pytest.mark.slow_test(300, reason="a real child starts on a copy of the product's files")
def test_a_detached_unit_that_runs_when_the_checkout_moves_loads_its_own_commit(install, tmp_path, monkeypatch):
    tree, _, home = install
    monkeypatch.setenv("T_PROBE", str(tmp_path))
    monkeypatch.setattr("gateway.systemd_scope.restart_safe_gateway_child_argv",
                        lambda argv, **_: type("D", (), {"argv": argv, "mode": "in_process"}))
    spawned = []

    def start(_sink):
        spawned.append(_SPAWN_CHILD(record={}, attempt_id="a1", profile_home=home, continuation=None,
                                    live_delegation_id=None))
        return spawned[0].popen

    try:
        late, data, prefix, _ = _after_a_deploy(tree, tmp_path, start)
    except AssertionError as exc:
        log = spawned[0].job_dir / "child.log"
        raise AssertionError(log.read_text(encoding="utf-8", errors="replace")[-3000:]) from exc
    assert (late, data, prefix) == ("A", "A", str(tree.parent / "venv.rel-a"))


@pytest.mark.slow_test(300, reason="a real child starts on a copy of the product's files")
@pytest.mark.parametrize("route", ["loop-stub", "detached-unit"])
def test_a_child_of_a_process_without_the_gateways_variable_uses_the_folder_too(
        install, recorded, tmp_path, monkeypatch, route):
    """``hermes kanban admit`` in a detached job, which itself runs on the recorded packages (t_0b9e6377)."""
    tree, commit, home = install
    monkeypatch.delenv("HERMES_CHECKOUT_VENV", raising=False)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tree), str(recorded)]))       # as activate_dependencies leaves it
    monkeypatch.setenv("T_PROBE", str(tmp_path))
    monkeypatch.setattr("gateway.systemd_scope.restart_safe_gateway_child_argv",
                        lambda argv, **_: type("D", (), {"argv": argv, "mode": "in_process"}))

    def start(sink):
        if route == "detached-unit":
            return _SPAWN_CHILD(record={}, attempt_id="a1", profile_home=home, continuation=None,
                                live_delegation_id=None).popen
        argv, env = _child(STUB, "-p", "default")
        kbd._propagate_module_import_root(argv, env)
        return subprocess.Popen(argv, env=env, stdout=sink, stderr=sink, cwd=tmp_path)

    late, data, prefix, package = _after_a_deploy(tree, tmp_path, start)
    release = str(tree.parent / "venv.rel-a")
    assert (late, data, prefix) == ("A", "A", release) and package.startswith(release)
    assert (cf.folders_root() / f"gen-{commit[:12]}").is_dir()


def test_an_interpreter_that_is_not_proven_to_be_this_checkouts_is_refused(install, recorded, caplog, monkeypatch):
    tree, _, _ = install
    monkeypatch.delenv("HERMES_CHECKOUT_VENV", raising=False)
    assert cf.enter(*_child(STUB))
    (tree / "venv").unlink()
    (tree / "venv").symlink_to(tree.parent / "venv.rel-b")
    monkeypatch.setattr(sys, "executable", str(tree.parent / "venv.rel-a" / "bin" / "python"))
    _falls_back(caplog, "not in the running venv")      # right packages, but another install's interpreter
    (tree / "venv").unlink()
    (tree / "venv").symlink_to(tree.parent / "venv.rel-a")
    note = tree / "venv" / ".uv-lock-blob"
    note.write_text("0" * 40 + "\n", encoding="utf-8")
    _falls_back(caplog, "not built from this commit's uv.lock")
    note.unlink()
    _falls_back(caplog, "not in the running venv")      # a venv from before PM has no note


def test_switched_off_nothing_is_built(install):
    _, _, home = install
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    argv, env = _child(STUB)
    before = list(argv), dict(env)
    assert cf.enter(argv, env) is False
    assert (argv, env) == before and not cf.folders_root().exists()


def test_with_a_relative_home_the_childs_import_path_does_not_depend_on_where_it_starts(install, monkeypatch):
    _, commit, home = install
    monkeypatch.chdir(home.parent)
    monkeypatch.setenv("HERMES_HOME", home.name)
    argv, env = _child(STUB)
    assert cf.enter(argv, env)
    assert env["PYTHONPATH"] == str(home.resolve() / "runtime" / "hermes-agent-commits" / f"gen-{commit[:12]}" / "checkout")


def _falls_back(caplog, why):
    argv, env = _child(STUB)
    before = list(argv), dict(env)
    caplog.clear()
    began = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=cf.__name__):
        assert cf.enter(argv, env) is False
    assert (argv, env) == before, "as today: from the checkout"
    line, = [r.getMessage() for r in caplog.records if "start=checkout" in r.getMessage()]
    assert why in line and "\n" not in line
    return time.monotonic() - began


def test_a_build_that_fails_starts_the_child_from_the_checkout(install, monkeypatch, caplog):
    tried = []

    def fails(*args):
        tried.append(args)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cf, "_write", fails)
    _falls_back(caplog, "No space left")
    _falls_back(caplog, "No space left")
    assert len(tried) == 1, "the next start does not build again at once"
    monkeypatch.setattr(cf, "RETRY_SECONDS", -1.0)
    _falls_back(caplog, "No space left")
    assert len(tried) == 2


def test_a_checkout_git_cannot_finish_leaves_no_folder(install, monkeypatch, caplog):
    monkeypatch.setattr(cf, "_read_git_revision_fingerprint", lambda root: "git:HEAD:" + "0" * 40)
    _falls_back(caplog, "could not be built")
    assert not [p.name for p in cf.folders_root().iterdir() if "gen-" in p.name]


def test_the_next_commits_folder_is_that_commit_whether_copied_or_written(install, monkeypatch, caplog):
    """The second folder starts as a copy of the first, which has bytecode and what a program left in it."""
    tree, first, _ = install
    (tree / "dropped_pkg").mkdir()
    (tree / "dropped_pkg" / "__init__.py").write_text("", encoding="utf-8")
    _git(tree, "add", "-A", "dropped_pkg")
    _git(tree, "commit", "-qm", "with a package")
    argv, env = _child(STUB)
    assert cf.enter(argv, env)
    old = Path(env["PYTHONPATH"])
    for folder in ("dropped_pkg", "utils"):
        (old / folder / "__pycache__").mkdir(exist_ok=True)
        (old / folder / "__pycache__" / "x.pyc").touch()
    (old / "left.py").touch()
    (old / "cli.py").write_text("changed by hand", encoding="utf-8")
    _git(tree, "checkout", "-q", "next")
    monkeypatch.setattr(cf, "_cow_copy", lambda src, names, dst: [      # a test's disk may not have copy-on-write
        shutil.copytree(src / name, dst / name, symlinks=True) for name in names])
    want = set(_git(tree, "ls-files").split("\n"))
    for copies in (True, False):
        if not copies:
            monkeypatch.setattr(cf, "_cow_copy", lambda *a: (_ for _ in ()).throw(OSError(95, "not supported")))
            shutil.rmtree(new.parent)
        argv, env = _child(STUB)
        with caplog.at_level(logging.INFO, logger=cf.__name__):
            assert cf.enter(argv, env)
        new = Path(env["PYTHONPATH"])
        assert new != old and (new / "probe_data.txt").read_text() == "B" and (old / "probe_data.txt").read_text() == "A"
        assert {str(p.relative_to(new)) for p in new.rglob("*") if not p.is_dir() and ".git" not in p.relative_to(new).parts
                and "__pycache__" not in p.parts} == want | {".bytecode-fingerprint"}
        assert _git(new, "rev-parse", "HEAD") == _git(tree, "rev-parse", "next") and not _git(new, "status", "--porcelain")
        assert (new / "cli.py").read_bytes() == (tree / "cli.py").read_bytes()
        assert not (new / "dropped_pkg").exists(), "it would import as an empty package"
    how = [r.getMessage().partition(" from ")[2] for r in caplog.records if "PHASE=commit_folder built" in r.getMessage()]
    assert how[-2] == "a copy" and "not supported" in how[-1], how


def test_a_stub_told_to_run_the_previous_commit_gets_that_commits_folder(install):
    """A pool host one deploy behind: the dispatcher names the commit both ends run."""
    from hermes_cli.kanban_loop_stub import COMMIT_ENV

    tree, before, _ = install
    _git(tree, "merge", "-q", "--ff-only", "next")
    argv, env = _child(STUB)
    env[COMMIT_ENV] = before
    kbd._propagate_module_import_root(argv, env)
    folder = Path(env["PYTHONPATH"])
    assert folder.parent.name == f"gen-{before[:12]}" and (folder / "probe_data.txt").read_text() == "A"


def test_a_directory_that_became_a_link_is_not_followed_when_old_bytecode_goes(tmp_path):
    tree, shared = tmp_path / "tree", tmp_path / "shared"
    (shared / "sub" / "__pycache__").mkdir(parents=True)
    (tree / "pkg" / "sub").mkdir(parents=True)
    (tree / "pkg" / "sub" / "module.py").touch()
    _git(tree, "init", "-q")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "A")
    first = _git(tree, "rev-parse", "HEAD")
    shutil.rmtree(tree / "pkg")
    (tree / "pkg").symlink_to(shared)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "B")
    second = _git(tree, "rev-parse", "HEAD")
    _git(tree, "checkout", "-q", first)
    cf._move(tree, second)
    assert (tree / "pkg").is_symlink() and (shared / "sub" / "__pycache__").is_dir()


def test_backups_leave_out_the_folders_and_nothing_of_the_users():
    from hermes_cli.backup import _should_exclude

    assert _should_exclude(Path("runtime/hermes-agent-commits/gen-0/checkout/cli.py"))
    assert not _should_exclude(Path("skills/custom/runtime/hermes-agent-commits/notes.md"))


def test_no_start_waits_longer_than_the_limit_and_later_ones_not_at_all(install, monkeypatch, caplog):
    written, real = [], cf._write

    def slow(*args):
        time.sleep(3)
        real(*args)
        written.append(args)

    monkeypatch.setattr(cf, "_write", slow)
    monkeypatch.setattr(cf, "WAIT_SECONDS", 0.5)
    assert 0.4 < _falls_back(caplog, "still being built") < 2.5
    _falls_back(caplog, "still being built")
    wait_until(lambda: cf.enter(*_child(STUB)), timeout=60)      # the build went on, and the next start has it
    assert len(written) == 1


def test_a_venv_built_for_another_lock_file_is_not_used_with_this_commit(install, caplog):
    tree, commit, _ = install
    note = tree / "venv" / ".uv-lock-blob"
    try:
        note.write_text("0" * 40 + "\n", encoding="utf-8")
        _falls_back(caplog, "not built from this commit's uv.lock")
        note.write_text(_git(tree, "rev-parse", f"{commit}:uv.lock") + "\n", encoding="utf-8")
        assert cf.enter(*_child(STUB))
    finally:
        note.unlink()


@pytest.fixture
def folders(tmp_path):
    """Three folders, last chosen an hour, 50 and 40 minutes ago."""
    made = []
    for n, minutes in enumerate((60, 50, 40)):
        gen = tmp_path / "folders" / f"gen-{n}"
        (gen / "checkout").mkdir(parents=True)
        os.utime(gen, (time.time() - minutes * 60,) * 2)
        made.append(gen)
    return made


def _left(folders):
    return sorted(p.name for p in folders[0].parent.iterdir() if not p.name.startswith(".choose"))


def test_a_folder_a_process_uses_and_the_newest_are_not_cleaned(folders):
    used = subprocess.Popen([sys.executable, "-c", "print(1, flush=True); input()"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(folders[0] / "checkout")})
    try:
        used.stdout.readline()
        assert cf.clean(folders[0].parent) == ["gen-1"]
        assert _left(folders) == ["gen-0", "gen-2"]
    finally:
        used.communicate(b"\n")
    assert cf.clean(folders[0].parent) == ["gen-0"]
    assert cf.clean(folders[0].parent) == [] and _left(folders) == ["gen-2"]


def test_a_folder_chosen_just_now_is_kept_before_its_process_shows(folders):
    assert cf._choose(folders[0])
    assert cf.clean(folders[0].parent) == ["gen-1", "gen-2"]


@pytest.mark.parametrize("python, kept", [("venv/bin/python", 3), ("usr/bin/python3", 1)], ids=["venv", "system"])
def test_a_process_that_cannot_be_read_keeps_every_folder_if_it_runs_a_venvs_python(folders, tmp_path, monkeypatch, python, kept):
    def denied(self):
        raise psutil.AccessDenied(self.pid)

    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "pyvenv.cfg").touch()
    monkeypatch.setattr(psutil.Process, "environ", denied)
    monkeypatch.setattr(psutil.Process, "name", lambda self: "python3")
    monkeypatch.setattr(psutil.Process, "cmdline", lambda self: [str(tmp_path / python), "-c", "pass"])
    cf.clean(folders[0].parent)
    assert len(_left(folders)) == kept


@pytest.mark.parametrize("limit, value, why", [
    ("MAX_FOLDERS", 1, "the limit is 1"), ("MIN_FREE_BYTES", 10**18, "GB free on this disk")])
def test_at_the_limit_the_child_starts_from_the_checkout(install, monkeypatch, caplog, limit, value, why):
    held = cf.folders_root() / "gen-held" / "checkout"
    held.mkdir(parents=True)
    monkeypatch.setattr(cf, limit, value)
    _falls_back(caplog, why)
    assert held.exists()


def test_a_build_removes_the_folders_nothing_uses(install):
    idle = cf.folders_root() / "gen-idle"
    (idle / "checkout").mkdir(parents=True)
    os.utime(idle, (1, 1))
    assert cf.enter(*_child(STUB))
    wait_until(lambda: not idle.exists(), timeout=60)
