"""``hermes kanban clone`` of hermes-home places hermes-skills at ``skills-shared/`` (card t_75fda1c5) and
hermes-browsers' roots at the pin (card t_499005ff).

hermes-home does not track that directory, so a fresh clone failed every home test that reads a file there. The
live tree has it as a nested clone; the survivor code must not take the untouched copy for a worker's own nested
repository, or no card with a hermes-home clone could complete.

GitHub URLs are rewritten onto local bare repos, so the real clone path runs with no network.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban, kanban_clone as kc, kanban_db as kb, kanban_db_workspace as kbw
from hermes_cli import kanban_survivor as survivor, worktree_cache as wc

HOME_URL = "https://github.com/ANG-Ventures/hermes-home.git"
SKILL = Path("general") / "_lib" / "hermes_home.py"


def _git(*args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          text=True, capture_output=True).stdout.strip()


def _origin(src: Path, slug: str, files: dict) -> Path:
    work = src / "work" / slug
    work.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=work)
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    _git("add", "-f", ".", cwd=work)
    _git("commit", "-qm", "init", cwd=work)
    (src / slug).parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "-q", "--bare", str(work), str(src / f"{slug}.git"), cwd=src)
    return work


@pytest.fixture
def origins(tmp_path, monkeypatch):
    src = tmp_path / "src"
    browsers = _origin(src, "ANG-Ventures/hermes-browsers", {f"{r}/v.py": "V = 'pin'\n" for r in kc.BROWSERS_ROOTS})
    pin = _git("rev-parse", "HEAD", cwd=browsers)
    (browsers / "scripts" / "browsers" / "v.py").write_text("V = 'after the pin'\n")
    _git("commit", "-qam", "newer", cwd=browsers)
    _git("push", "-q", str(src / "ANG-Ventures" / "hermes-browsers.git"), "main", cwd=browsers)
    home = _origin(src, "ANG-Ventures/hermes-home", {
        ".gitignore": "skills-shared/\n" + "".join(f"/{r}/\n" for r in kc.BROWSERS_ROOTS), "a.txt": "x\n",
        "scripts/s.py": "", "fleet/f.py": "", str(kc.BROWSERS_PIN): pin + "\n"})
    _git("checkout", "-q", "-b", "old", cwd=home)
    (home / "skills-shared").mkdir()
    (home / "skills-shared" / "tracked.md").write_text("from home\n")
    _git("add", "-f", ".", cwd=home)
    _git("commit", "-qm", "before the split", cwd=home)
    _git("push", "-q", str(src / "ANG-Ventures" / "hermes-home.git"), "old", cwd=home)
    _origin(src, "ANG-Ventures/hermes-skills", {str(SKILL): "HOME = 1\n", ".gitignore": "__pycache__/\n"})
    _origin(src, "ANG-Ventures/hermes-agent", {"a.txt": "x\n"})
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{src}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    monkeypatch.setenv(kc.MIRRORS_ENV, str(tmp_path / "mirrors"))
    monkeypatch.setenv(kc.HOOKS_ROOT_ENV, str(tmp_path / "no-hooks-root"))
    monkeypatch.setattr(wc, "host_config", lambda: {})
    return src


def _clone(*argv) -> int:
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers(dest="cmd"))
    return kanban.kanban_command(parser.parse_args(["kanban", "clone", "-q", *map(str, argv)]))


def test_hermes_home_clone_gets_skills_shared_as_a_real_nested_clone(origins, tmp_path):
    dest = tmp_path / "home"
    assert _clone(HOME_URL, dest) == 0
    placed = dest / "skills-shared"
    assert (placed / SKILL).read_text() == "HOME = 1\n"
    assert (placed / ".git").is_dir() and not placed.is_symlink()
    assert _git("config", "remote.origin.url", cwd=placed) == "https://github.com/ANG-Ventures/hermes-skills.git"
    assert _git("status", "--porcelain", cwd=dest) == ""


def test_hermes_home_clone_gets_the_browsers_roots_at_its_pin(origins, tmp_path):
    dest = tmp_path / "home"
    assert _clone(HOME_URL, dest) == 0
    assert [(dest / r / "v.py").read_text() for r in kc.BROWSERS_ROOTS] == ["V = 'pin'\n"] * 3
    assert _git("status", "--porcelain", cwd=dest) == ""
    assert not list((dest / ".git").glob("browsers-*"))


def test_browsers_switch_turns_only_them_off(origins, tmp_path, monkeypatch):
    monkeypatch.setattr(wc, "host_config", lambda: {"kanban": {"clone_browsers": False}})
    assert _clone(HOME_URL, tmp_path / "home") == 0
    assert not (tmp_path / "home" / "scripts" / "browsers").exists()
    assert (tmp_path / "home" / "skills-shared").is_dir()


def test_a_failed_browsers_clone_is_said_and_keeps_the_home_clone(origins, tmp_path, capsys):
    (origins / "ANG-Ventures" / "hermes-browsers.git").rename(tmp_path / "gone.git")
    assert _clone(HOME_URL, tmp_path / "home") == 0
    assert (tmp_path / "home" / "a.txt").is_file()
    assert "fleet/browsers NOT placed" in capsys.readouterr().err


def test_a_local_hermes_home_source_gets_it_too(origins, tmp_path):
    local = tmp_path / "local"
    _git("clone", "-q", HOME_URL, str(local), cwd=tmp_path)
    assert _clone(local, tmp_path / "home") == 0
    assert (tmp_path / "home" / "skills-shared" / SKILL).is_file()


@pytest.mark.parametrize("argv", [
    ["https://github.com/ANG-Ventures/hermes-agent.git"], ["--no-checkout", HOME_URL], ["--sparse", HOME_URL],
])
def test_other_repos_and_partial_trees_get_nothing(origins, tmp_path, argv):
    assert _clone(*argv, tmp_path / "d") == 0
    assert not (tmp_path / "d" / "skills-shared").exists()


def test_a_commit_that_tracks_skills_shared_keeps_its_own(origins, tmp_path):
    assert _clone("-b", "old", HOME_URL, tmp_path / "home") == 0
    assert [p.name for p in (tmp_path / "home" / "skills-shared").iterdir()] == ["tracked.md"]


def test_config_switch_turns_it_off(origins, tmp_path, monkeypatch):
    monkeypatch.setattr(wc, "host_config", lambda: {"kanban": {"clone_skills_shared": False}})
    assert _clone(HOME_URL, tmp_path / "home") == 0
    assert not (tmp_path / "home" / "skills-shared").exists()


def test_a_failed_skills_clone_is_said_and_keeps_the_home_clone(origins, tmp_path, capsys):
    (origins / "ANG-Ventures" / "hermes-skills.git").rename(tmp_path / "gone.git")
    assert _clone(HOME_URL, tmp_path / "home") == 0
    assert (tmp_path / "home" / "a.txt").is_file()
    assert "skills-shared NOT placed" in capsys.readouterr().err


@pytest.fixture
def card(origins, tmp_path, monkeypatch):
    """A scratch card whose worker cloned hermes-home."""
    monkeypatch.setattr(survivor, "_temporary_roots", lambda: [tmp_path / "temporary"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="home change")
        ws = kbw.resolve_workspace(kb.get_task(conn, tid))
        kbw.set_workspace_path(conn, tid, ws)
        assert _clone(HOME_URL, ws / "repo") == 0
        yield conn, tid, ws / "repo"


def test_a_card_completes_beside_the_untouched_copy(card):
    conn, tid, repo = card
    (repo / "a.txt").write_text("work\n")
    pycache = repo / "skills-shared" / "general" / "_lib" / "__pycache__"
    pycache.mkdir()
    (pycache / "hermes_home.cpython-314.pyc").write_bytes(b"x")
    assert kb.complete_task(conn, tid, metadata={"changed_files": ["a.txt"]})
    patch = next(Path(a.stored_path) for a in kb.list_attachments(conn, tid) if a.filename.endswith(".patch"))
    assert b"+work" in patch.read_bytes()


def _edit(skills):
    (skills / SKILL).write_text("HOME = 2\n")


def _untracked(skills):
    (skills / "new.md").write_text("new\n")


def _commit_on_branch(skills):
    _edit(skills)
    _git("checkout", "-q", "-b", "side", cwd=skills)
    _git("commit", "-qam", "side work", cwd=skills)
    _git("checkout", "-q", "main", cwd=skills)


def _stash(skills):
    _edit(skills)
    _git("stash", cwd=skills)


def _unmark(skills):
    _git("config", "--unset", kc.PLACED_AT, cwd=skills)


@pytest.mark.parametrize("work", [_edit, _untracked, _commit_on_branch, _stash, _unmark])
def test_a_copy_that_may_hold_work_is_still_refused(card, work):
    conn, tid, repo = card
    work(repo / "skills-shared")
    with pytest.raises(survivor.SurvivorUnavailable, match="nested repository"):
        kb.complete_task(conn, tid, metadata={"changed_files": ["a.txt"]})
