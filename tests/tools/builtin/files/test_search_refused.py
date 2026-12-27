"""What search_files leaves out because the read rules refuse it: all of it, before an engine reads it, however
the search root or a file name is spelled, and nothing else (t_ed480ab5)."""

import os
import random
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import file_safety
from agent.file_safety import get_read_block_error, read_rules
from terminal_backends.local import LocalEnvironment
from tools.builtin.files import refused
from tools.builtin.files.operations import ShellFileOperations
from tests.tools.builtin.files.search_refused_lanes import _FILES, _TREES, _search, _write
from tests.tools.builtin.files.search_refused_lanes import (  # noqa: PLC0414 -- fixtures: the self-alias keeps F811 quiet
    lane as lane, ops as ops, refused_rows as refused_rows)

pytestmark = pytest.mark.platforms("linux", "macos")


# --- the spelling of the search root ------------------------------------------------------------

_SPELLINGS = {  # the home's folder: (directory the search runs in, path it is given; {} is the home)
    "home": [
        ("", "{}//"), ("", "{}///"), ("", "home//"), ("", "././home"), ("", "home/."), ("", ".//home"), ("home", "./."), ("home", "././."),
        ("home", "../home//./"), ("ho", "{}"), ("ho", "{}//"), ("/", "{}")],  # rg takes its own directory off as bytes: ``ho`` too
    "ho\u00a0me": [("", "{}"), ("", "././ho\u00a0me//")],
    "wide\u3000/ho\u3000me": [("", "{}"), ("wide\u3000", "./ho\u3000me")],
}


@pytest.mark.parametrize("name", _SPELLINGS)
def test_refused_matches_show_in_nothing_however_the_root_is_spelled(tmp_path, monkeypatch, ops, refused_rows, name):
    """``home//`` switched the exclusions off: 120 s and no rows, against 3 s beside files without a match."""
    home = tmp_path / name
    monkeypatch.setenv("HERMES_HOME", str(home))
    (tmp_path / "ho").mkdir()
    for i in range(5):
        _write(home / f"r{i}.txt")
    replies, seconds = [], []
    for word in ("nothing\n", "needle\n"):
        _write(home / "auth.json", word * 50_000)
        for i in range(500):
            _write(home / "vault" / f"{i}.txt", word)
        start = time.monotonic()
        replies.append([_search(path.format(home), cwd=tmp_path / cwd, limit=limit)
                        for cwd, path in _SPELLINGS[name] for limit in (3, 50)])
        seconds.append(time.monotonic() - start)
    assert not refused_rows
    for at, (miss, hit) in enumerate(zip(*replies)):
        if miss.get("truncated"):  # which rows a cut page holds varies between runs of a parallel engine
            miss, hit = ({**reply, "matches": len(reply["matches"])} for reply in (miss, hit))
        assert miss == hit and "limit_reason" not in hit, _SPELLINGS[name][at // 2]
        assert hit["total_count"] == (5 if at % 2 else 4)
    assert seconds[1] <= 2 * seconds[0] + 2  # two seconds for a busy host


# --- nothing else is left out -------------------------------------------------------------------

_GLOBS = [None, "*", "*.py", "{*.py,*.txt}", "[a-z]*.py", "{.env,*.py}", ".env*", ".[e]nv", "!*.md", ".env ", "{*.txt,*.py}*", "\\.env*"]


def _odd_tree(home: Path, rnd: random.Random) -> None:
    """Files and folders with the names the read rules know, in and out of the places they mean."""
    names = [".env", ".ENV", ".env.local", ".env.\u017ftaging", ".env.te\ufb06", ".envrc", "auth.json", "proxy_token", ".op.env", "vault", "webapp",
             "mcp-tokens", "skills", ".hub", "auth", "google_oauth.json", "cache", "bws_cache.json", "platforms", "pairing",
             "lib", "proj", "profiles", "p"]
    leaves = [*names, "site.py", "readme.txt", ".env.sample", "notes.md"]
    for place in ("proxy_token", ".env", "webhook_subscriptions.json"):  # folders, in the places of refused files
        if rnd.random() < 0.6:
            _write(home / place / rnd.choice(["lib/site.py", "readme.txt", ".env.sample"]))
    for _ in range(40):
        path = home.joinpath(*rnd.choices(names, k=rnd.randint(0, 3)), rnd.choice(leaves))
        if not path.exists() and not any(parent.is_file() for parent in path.parents):
            _write(path)


@pytest.mark.parametrize("seed", range(2))
def test_every_file_the_read_rules_allow_is_still_found(tmp_path, monkeypatch, ops, refused_rows, seed):
    """A brace glob hid every folder named ``.env`` (a virtualenv), and a folder named ``proxy_token`` was refused."""
    rnd = random.Random(seed)
    home = tmp_path / "home"
    _odd_tree(home, rnd)
    config = _write(tmp_path / "ripgreprc", "--hidden\n" if seed % 2 else "")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    roots = [home, tmp_path, *(path for path in (home / ".env" / "lib", home / "proj", home / "profiles") if path.is_dir())]
    for file_glob in _GLOBS:
        root = f"{rnd.choice(roots)}{rnd.choice(['', '', '/', '//'])}"
        everything = ops.search("needle", path=root, file_glob=file_glob, output_mode="files_only", limit=500)
        found = _search(root, file_glob=file_glob, output_mode="files_only", limit=500)
        wanted = {os.path.realpath(path) for path in everything.files if not get_read_block_error(path)}
        assert not everything.error and set(map(os.path.realpath, found.get("files", []))) == wanted, (root, file_glob)
    assert not refused_rows
    names = {pattern: ops.search(pattern, path=str(home), target="files", limit=500).files for pattern in ("*", "*.py", "{*.py,*.txt}")}
    for pattern, files in names.items():
        found = _search(home, pattern=pattern, target="files", limit=500).get("files", [])
        assert found == sorted(path for path in files if not get_read_block_error(path)), pattern
    # A listing also names folders, and one with the name of a refused file is left to the check on each row.
    assert not [path for path in refused_rows if not os.path.isdir(path)]


def test_a_folder_named_like_a_refused_file_can_be_searched(tmp_path, ops):
    home = tmp_path / "home"
    token, inner = _write(home / "proxy_token" / "readme.txt"), _write(home / ".env" / "lib" / "site.py")
    assert _search(home / ".env" / "lib", output_mode="files_only")["files"] == [str(inner)]
    assert _search(home, output_mode="files_only")["files"] == [str(token)]  # ``.env`` is hidden


@pytest.mark.skipif(shutil.which("rg") is None, reason="rg not installed")
def test_the_exclusions_take_back_exactly_the_refused_names_a_glob_selects(tmp_path):
    names = [".env", ".ENV", ".env.local", ".env.\u017ftaging", ".env.te\ufb06", ".envrc", ".env.sample", "a.py", "x.txt"]
    folders = ("", "src", "src/a/.env.local", ".venv/.env", "src/.env.local", ".ENV.Test")
    for folder in folders:
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for folder in folders:
        for name in names:
            if not (tmp_path / folder / name).is_dir():
                _write(tmp_path / folder / name)
    shell = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path))).shell

    def rg(file_glob, args=()):
        words = f"rg --no-config --hidden -l --null --glob={shell.quote(file_glob)} {' '.join(args)} needle ."
        done = subprocess.run(["bash", "-c", words], cwd=tmp_path, capture_output=True, text=True, check=False)
        assert done.returncode in (0, 1), (file_glob, done.stderr)
        return set(done.stdout.split("\0")) - {""}

    for file_glob in (".env", ".ENV*", ".env ", ".env*", "*", "**", "src/**", "src/.env*", "/.env", "**/.e?v", ".env.??taging", ".env.[!l]*",
                      "{.env,*.py}", "{src/a/.env,.envrc}", ".env{,.local}", "{*.{py,txt},.en[v]*}", "\\.env", "src/\\.env.l*", "[.]env*", "!.env", ".env/",
                      "{*.py,*.txt}", ".env.te\ufb06", "#.env", ".[a-e]nv{.*,rc}"):
        selected = rg(file_glob)
        wanted = {path for path in selected if not file_safety.is_project_env_basename(os.path.basename(path))}
        assert rg(file_glob, refused.rg_refused_args(shell, {}, file_glob)) == wanted, file_glob
    assert len(refused._refused_in_glob("{a,b}" * 12 + "*")) == len(refused.refused_name_globs()) + 1  # too many to work out


# --- the list of places -------------------------------------------------------------------------


def test_the_refused_places_are_these(tmp_path, monkeypatch):
    """Written out on purpose: an entry that goes missing opens that place to reads and searches."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    profile = tmp_path / "home" / "profiles" / "p"
    profile.mkdir(parents=True)
    places = read_rules()
    for found, names in ((places.file_places, _FILES), (places.tree_places, _TREES)):
        for home in (tmp_path.resolve() / "home", profile.resolve()):
            below = {str(place.relative_to(home)) for place in found if place.is_relative_to(home)}
            assert {name for name in below if not name.startswith("profiles")} == set(names)


@pytest.mark.parametrize("lane", ["native"], indirect=True)
@pytest.mark.parametrize("profile", ["", "profiles/p/"])
def test_no_refused_place_is_read(tmp_path, ops, refused_rows, profile):
    home = tmp_path / "home" / profile
    for name in _FILES:
        _write(home / name)
    for name in _TREES:
        _write(home / name / "deep" / "x.txt")
    good = _write(home / "mine.txt")
    for root in (tmp_path / "home", tmp_path):
        assert _search(root, output_mode="files_only")["files"] == [str(good)] and not refused_rows
    for name in (*_FILES, *(f"{name}/deep/x.txt" for name in _TREES)):
        assert get_read_block_error(str(home / name)), name


# --- a backend whose files are not this host's ----------------------------------------------------


@pytest.mark.parametrize("prefix", [":", "echo motd", "set -x"])
def test_another_machine_is_asked_which_places_are_folders(tmp_path, monkeypatch, prefix):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    inner = LocalEnvironment(cwd=str(tmp_path))
    env = SimpleNamespace(is_local=False, uses_host_filesystem=False, cwd=str(tmp_path),
                          execute=lambda command, **kw: inner.execute(f"{prefix}; {command}", **kw))
    shell = ShellFileOperations(env).shell
    home = _write(tmp_path / "home" / "auth.json").parent
    _write(home / "proxy_token" / "readme.txt")
    _write(home / "vault" / "x.txt")
    found = refused.refused_below(shell, str(home), read_rules())
    assert {"auth.json", "vault"} <= set(found) and all((home / name).exists() for name in found) and "proxy_token" not in found
    assert refused.refused_below(shell, str(home / "proxy_token"), read_rules()) == []
    assert refused.refused_below(shell, str(home / "auth.json"), read_rules()) is None
    env.execute = lambda command, **kw: {"output": "", "returncode": 1}
    assert {"auth.json", "proxy_token", "vault"} <= set(refused.refused_below(shell, str(home), read_rules()))


# --- the guards nothing else holds ----------------------------------------------------------------


def test_a_refused_folder_is_no_search_root(tmp_path, ops, refused_rows):
    """``ReadRules.in_tree`` tells a refused folder from one that only has the name of a refused file."""
    home = tmp_path / "home"
    _write(home / "vault" / "deep" / "x.txt")
    _write(home / "proxy_token" / "readme.txt")
    rules = read_rules()
    for name, inside in (("vault", True), ("vault/deep", True), ("skills/.hub", True), ("proxy_token", False), ("vaults", False)):
        assert rules.in_tree(str(home.resolve() / name)) is inside, name
    for name in ("vault", "vault/deep"):
        assert refused.refused_below(ops.shell, str(home / name), rules) is None
    good = _write(tmp_path / "work" / "a.txt")
    assert _search(f"{home}/vault,{good.parent}", output_mode="files_only")["files"] == [str(good)] and not refused_rows


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_file_that_is_refused_only_while_it_is_read_is_reported_as_refused(tmp_path, ops):
    """A link that changes meanwhile: judged on both sides of the read, and a patch says so."""
    path = _write(tmp_path / "work" / "a.txt", "one\ntwo\n")
    secret = _write(tmp_path / "home" / "auth.json", "one\ntwo\n")
    link = tmp_path / "work" / "link.txt"
    for first, last, wanted in ((path, path, False), (secret, path, True), (path, secret, True)):
        link.unlink(missing_ok=True)
        link.symlink_to(first)

        def read(name):
            link.unlink()
            link.symlink_to(last)
            return b"one\ntwo\n", None

        assert refused.read_judged(ops.searcher, str(link), read)[1] is wanted
    assert ops.patch_replace(str(path), "absent text", "x")._read_refused is False
    assert ops.patch_replace(str(secret), "one", "x").error  # refused as a write target
    env = _write(tmp_path / "work" / ".env", "one\ntwo\n")
    assert ops.patch_replace(str(env), "absent text", "x")._read_refused is True
