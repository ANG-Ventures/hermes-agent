"""What search_files leaves out because the read rules refuse it: all of it, before an engine reads it, however
the search root or a file name is spelled, and nothing else (t_ed480ab5)."""

import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import file_safety
from agent.file_safety import get_read_block_error, read_rules
from terminal_backends.local import LocalEnvironment
from tools.builtin.files import refused
from tools.builtin.files import search as file_search
from tools.builtin.files import tool as file_tool
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.tool import search_tool

pytestmark = pytest.mark.platforms("linux", "macos")
LANES = ["native", "shell", "grep"]


@pytest.fixture(params=LANES)
def lane(request):
    return request.param


@pytest.fixture
def ops(tmp_path, monkeypatch, lane):
    """The file operations a search in ``lane`` uses, with ``tmp_path/home`` as the Hermes home."""
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    ops = ShellFileOperations(LocalEnvironment(cwd=str(tmp_path)))
    if not ops.shell.has_command("grep" if lane == "grep" else "rg"):
        pytest.skip("search engine not installed")
    if lane == "grep":
        real = ops.shell.has_command
        monkeypatch.setattr(ops.shell, "has_command", lambda cmd, cwd=None: cmd != "rg" and real(cmd, cwd))
    monkeypatch.setattr(file_tool, "_get_file_ops", lambda task_id="default": ops)
    return ops


@pytest.fixture
def refused_rows(monkeypatch):
    """The refused paths an engine printed, which it should never have read."""
    rows = []
    real = file_tool._search_call

    def spy(task_id, ran_in):
        call = real(task_id, ran_in)
        checked = call.refused
        call.refused = lambda path: checked(path) and (rows.append(path) or True)
        return call

    monkeypatch.setattr(file_tool, "_search_call", spy)
    return rows


def _write(path: Path, text: str = "needle\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


_calls = iter(range(10**9))


def _search(path, cwd=None, **options) -> dict:
    """One reply, without the order a parallel engine happens to print in."""
    task = f"t-refused-{next(_calls)}"
    if cwd is not None:
        from tools.terminal_tool import record_session_cwd
        record_session_cwd(task, str(cwd))
    reply = json.loads(search_tool(pattern=options.pop("pattern", "needle"), path=str(path), task_id=task, **options))
    for key in ("matches", "files"):
        if key in reply:
            reply[key] = sorted(map(str, reply[key]))
    if "matches_text" in reply:
        reply["matches_text"] = sorted(reply["matches_text"].splitlines())
    return reply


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


# --- names in another spelling, links -----------------------------------------------------------


@pytest.mark.parametrize("name", [".env.\u017ftaging", ".ENV.te\ufb06"])
def test_an_env_name_with_a_folding_letter_is_not_read(tmp_path, ops, refused_rows, name):
    assert get_read_block_error(str(tmp_path / "work" / name))
    good = _write(tmp_path / "work" / "a.txt")
    shut = _write(tmp_path / "work" / "p" / name)
    if hasattr(os, "geteuid") and os.geteuid():
        shut.chmod(0)  # an engine that opens it reports an unreadable path
    for file_glob in (None, "*", ".env*", "{.env*,*.txt}"):
        replies = []
        for word in ("nothing\n", "needle\n"):
            for i in range(5):
                _write(tmp_path / "work" / f"d{i}" / name, word)
            replies.append(_search(tmp_path / "work", file_glob=file_glob))
        assert replies[0] == replies[1] and "unreadable" not in str(replies)
        # grep and find read no braces
        assert replies[0]["total_count"] == (file_glob in (None, "*") or (file_glob[0] == "{" and ops.shell.has_command("rg")))
    assert good.exists() and not refused_rows


@pytest.mark.parametrize("limit", [2, 50])
def test_a_refused_file_behind_a_followed_link_changes_no_count(tmp_path, monkeypatch, ops, limit):
    """No exclusion names a link's path, so here the check on each row has to do it, before the page is cut."""
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(_write(tmp_path / "ripgreprc", "--follow\n--sort=path\n")))
    for i in range(4):
        _write(tmp_path / "work" / f"mine{i}.txt")
    (tmp_path / "work" / "link").symlink_to(tmp_path / "home")
    replies = []
    for word in ("nothing\n", "needle\n"):
        for i in range(20):
            _write(tmp_path / "home" / "vault" / f"secret{i}.txt", word)
        replies.append([_search(tmp_path / "work", output_mode=mode, limit=limit) for mode in ("content", "files_only", "count")])
    assert replies[0] == replies[1] and "secret" not in str(replies)
    assert "secret" not in str(_search(tmp_path / "work", pattern="*", target="files"))
    assert [reply["total_count"] for reply in replies[1]][1:] == ([3, 2] if limit == 2 else [4, 4])


# --- the list of places -------------------------------------------------------------------------

_FILES = [
    "auth.json", "auth.json.corrupt", "auth.lock", ".anthropic_oauth.json", ".env", ".op.env", "webhook_subscriptions.json",
    "auth/google_oauth.json", "bws_cache.json", "bws_cache.enc.json", "op_cache.json", "photon-sidecar.json", "cache/bws_cache.json",
    "cache/bws_cache.enc.json", "cache/op_cache.json", "runtime/photon-sidecar.json", "proxy_token", "google_token.json",
    "google_client_secret.json", "google_oauth_pending.json"]
_TREES = [
    "skills/.hub", "mcp-tokens", "browser-profile", "vault", "webapp", "pairing", "platforms/pairing", "whatsapp/session",
    "platforms/whatsapp/session", "matrix/store", "platforms/matrix/store", "backend_migration"]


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


# --- time ---------------------------------------------------------------------------------------


def test_the_refused_places_are_worked_out_a_few_times_per_search(tmp_path, monkeypatch, ops):
    """With 25 profiles that took 110 ms for every path in the answer."""
    for i in range(300):
        _write(tmp_path / "work" / f"{i}.txt")
    calls = []
    real = file_safety._credential_store_dirs
    monkeypatch.setattr(file_safety, "_credential_store_dirs", lambda **kw: calls.append(1) or real(**kw))
    for path, options in ((tmp_path / "work", {}), (tmp_path / "work", {"pattern": "NEEDLE"}), (tmp_path / "work" / "gone", {})):
        calls.clear()
        _search(path, limit=500, **options)
        assert len(calls) <= 6, calls  # the search root twice, then once for each list of rows


def _all_time_used(monkeypatch, ops, seconds_per_run):
    """A clock that moves ``seconds_per_run`` (or all the time given, if less) with each engine run. Returns those runs."""
    used = []
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + sum(used))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)
    real = ops.searcher._run_rg_rows

    def run(words, fetch, timeout, **options):
        rows = real(words, fetch, timeout, **options)
        used.append(min(seconds_per_run, timeout))
        return rows._replace(exit_code=124, limit_reason="search_timeout") if timeout < seconds_per_run else rows

    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    return used


@pytest.mark.parametrize("lane", ["native"], indirect=True)
@pytest.mark.parametrize("pattern", ["needle", "NEEDLE", "n(o)pe"])
@pytest.mark.parametrize("seconds", [20, 45, 100])
def test_one_time_limit_covers_the_search_and_its_hints(tmp_path, monkeypatch, ops, seconds, pattern):
    """Each hint had 30 s of its own, on top of the 60 of the search."""
    _write(tmp_path / "work" / "a.txt")
    _write(tmp_path / "work" / ".hidden.txt")
    used = _all_time_used(monkeypatch, ops, seconds)
    reply = _search(tmp_path / "work", pattern=pattern)
    assert used and sum(used) <= 61
    assert (reply.get("limit_reason") == "search_timeout") is (seconds > 60)
    assert reply["total_count"] == (pattern == "needle")


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_folders_searched_after_the_time_is_up_are_reported_as_cut(tmp_path, monkeypatch, ops):
    for name in "abc":
        _write(tmp_path / name / "x.txt")
    used = _all_time_used(monkeypatch, ops, 100)
    reply = _search(f"{tmp_path}/a,{tmp_path}/b,{tmp_path}/c")
    assert reply["truncated"] and reply["limit_reason"] == "search_timeout" and reply["total_count"] < 3 and sum(used) <= 61


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_file_name_search_cut_while_it_sorts_keeps_its_folders_and_says_so(tmp_path, monkeypatch, ops):
    """It answered with the files alone, as if complete, and only a kill ended the loop that stats each folder."""
    names = {str(_write(tmp_path / "work" / f"{i}.txt")) for i in range(3)}
    for i in range(40):
        (tmp_path / "work" / f"d{i}").mkdir()
        names.add(str(tmp_path / "work" / f"d{i}"))
    real = ops.shell.run

    def slow_stat(command, *args, **options):
        if "stat -c%Y" in command:  # a second for each path, and nothing but the loop's own clock to end it
            command, options["timeout"] = f'stat() {{ sleep 1; command stat "$@"; }}; {command}', 300
        return real(command, *args, **options)

    monkeypatch.setattr(ops.shell, "run", slow_stat)
    monkeypatch.setattr(refused, "_SEARCH_SECONDS", 10)
    start = time.monotonic()
    reply = _search(tmp_path / "work", pattern="*", target="files", limit=200, order="modified")
    took = time.monotonic() - start
    assert set(reply["files"]) == names and reply["truncated"] and reply["limit_reason"] == "search_timeout"
    assert took < 30  # 10 and a busy host; one stat for each folder alone takes 40


@pytest.mark.parametrize("lane", ["native"], indirect=True)
@pytest.mark.parametrize("locked", [False, True])
def test_a_file_name_search_that_lost_its_folders_to_the_time_limit_says_so(tmp_path, monkeypatch, ops, locked):
    if locked and os.geteuid() == 0:
        pytest.skip("root reads mode-000 folders")
    (tmp_path / "work" / "sub").mkdir(parents=True)
    (tmp_path / "work" / "sub").chmod(0 if locked else 0o755)
    monkeypatch.setattr(ops.searcher, "_search_directories_with_find", lambda *args: ([], "search_timeout"))
    reply = _search(tmp_path / "work", pattern="*", target="files")
    (tmp_path / "work" / "sub").chmod(0o755)  # the test runner removes it
    assert reply["total_count"] == 0 and reply["truncated"] and reply["limit_reason"] == "search_timeout"
    assert ("unreadable" in reply.get("warning", "")) is locked


def test_waiting_for_another_search_costs_no_search_time(tmp_path, monkeypatch, ops):
    _write(tmp_path / "work" / "a.txt")
    waited = []
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + sum(waited))
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", clock)
    real = file_search._acquire_filename_search_roots
    monkeypatch.setattr(file_search, "_acquire_filename_search_roots", lambda keys: waited.append(500) or real(keys))
    reply = _search(tmp_path / "work", pattern="*.txt", target="files")
    assert waited and reply["files"] == [str(tmp_path / "work" / "a.txt")] and "limit_reason" not in reply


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


# --- odd places and many of them (t_f90d0f52) -----------------------------------------------------


@pytest.mark.parametrize("folder,name,file_glob", [
    (".env", ".env.production", "*"), (".env", ".env.production", ".*"), (".env", ".envrc", "{*,x/y}"),
    (".env.l", ".env.local", "**/*"), (".env.te", ".env.te\ufb06", "*"), (".env", ".env.local", "{a,b,}" * 12 + "*")])
def test_an_env_file_whose_name_goes_on_from_the_working_directory_is_not_read(tmp_path, ops, refused_rows, folder, name, file_glob):
    """rg takes its directory off as bytes: from ``/p/.env``, ``/p/.env.production`` is ``.production`` to a glob."""
    work = tmp_path / "work"
    _write(work / folder / "inside.txt")
    _write(work / "a.txt")
    replies = []
    for word in ("nothing\n", "needle\n"):
        _write(work / name, word * 1000)
        replies.append(_search(work, cwd=work / folder, file_glob=file_glob, limit=500))
    assert replies[0] == replies[1] and not refused_rows


def test_an_ordinary_file_is_found_beside_an_env_file_rg_cannot_tell_from_it(tmp_path, ops):
    """Both are ``.production`` to a glob. The refused one is then left to the check on each row."""
    work = tmp_path / "work"
    ordinary, _ = _write(work / ".env" / ".production"), _write(work / ".env.production")
    reply = _search(work, cwd=work / ".env", file_glob="*", output_mode="files_only")
    assert reply.get("files", []) == ([str(ordinary)] if ops.shell.has_command("rg") else [])  # grep skips hidden folders


def _full_home(home: Path, profiles: int) -> None:
    for place in (home, *(home / "profiles" / f"profile-{i:03}" for i in range(profiles))):
        for name in _FILES:
            _write(place / name)
        for name in _TREES:
            _write(place / name / "x.txt")
        _write(place / "mine.txt")


@pytest.mark.parametrize("options", [
    {"output_mode": "files_only"}, {"pattern": "*.txt", "target": "files"}, {"pattern": "NEEDLE"}], ids=["content", "names", "hint"])
def test_a_home_with_many_profiles_can_be_searched(tmp_path, monkeypatch, refused_rows, ops, options):
    """Linux takes 128 KiB in one argument of bash: ``Argument list too long``. On macOS rg ended with ``error
    building NFA``, and with grep the hint, which asks rg, went missing."""
    home = tmp_path / ("h" * 60) / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _full_home(home, 100)
    mine = sorted(map(str, home.rglob("mine.txt")))
    reply = _search(home, limit=200, **options)
    assert "error" not in reply and not refused_rows
    if options.get("pattern") == "NEEDLE":
        assert reply["total_count"] == 0 and "casing" in reply.get("warning", ""), reply
    else:
        assert reply["files"] == mine and len(mine) == 101


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_the_exclusions_of_many_profiles_stay_few_where_case_is_ignored(tmp_path, monkeypatch, ops):
    """7,900 words for this home before paths were put together, and rg gave up at some 5,000; 52 since."""
    monkeypatch.setattr(refused, "_FOLDS_CASE", True)
    home = tmp_path / "home"
    _full_home(home, 40)
    places = refused.refused_below(ops.shell, str(home), read_rules())
    assert len(places) > 1000
    for cwd in (tmp_path, home, home / "profiles"):
        words = shlex.split(" ".join(refused.rg_refused_args(ops.shell, {str(home): places}, None, cwd=str(cwd))))
        assert len(words) <= 100, (cwd, len(words))


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_many_profiles_can_be_searched_where_case_is_ignored(tmp_path, monkeypatch, ops, refused_rows):
    """macOS: rg ended with ``error building NFA`` from some 25 profiles on. Each lacks other places here."""
    monkeypatch.setattr(refused, "_FOLDS_CASE", True)
    home = tmp_path / "home"
    _full_home(home, 50)
    for i in range(50):
        for name in _FILES[i % 7::7]:
            (home / "profiles" / f"profile-{i:03}" / name).unlink()
    for cwd in (tmp_path, home, home / "profiles"):
        found = _search(home, cwd=cwd, output_mode="files_only", limit=200)
        assert "error" not in found and found["total_count"] == 51, cwd
    assert not refused_rows


def test_paths_put_together_match_those_paths_and_nothing_else(tmp_path):
    if not (rg := shutil.which("rg")):
        pytest.skip("rg not installed")
    assert sorted(refused._rg_together(["v", "v/a", "v/b"])) == ["v", "v/{a,b}"]
    pick = random.Random(7)
    parts = ["a", "b", "B2", "p-1", "x,y", "{c}", "[d]", "e f", "wide\u3000", "\u00e9", "g*", "back\\s", "!h"]
    for round_ in range(25):
        base = tmp_path / str(round_)
        paths = {"/".join(pick.choice(parts) for _ in range(pick.randint(1, 4))) + ".t" for _ in range(60)}
        for path in paths:
            _write(base / path)
        out = set(pick.sample(sorted(paths), 25))
        globs = [word for glob in refused._rg_together(sorted(out)) for word in ("--iglob", f"!/{glob}")]
        listed = subprocess.run([rg, "--files", "--hidden", "--no-ignore", *globs], cwd=base, capture_output=True, text=True, check=False)
        assert listed.returncode in (0, 1) and set(listed.stdout.splitlines()) == paths - out, sorted(out)


@pytest.mark.parametrize("root", ["-work", "(", "!", ","])
def test_a_relative_root_find_could_take_for_an_option_is_searched(tmp_path, monkeypatch, ops, refused_rows, root):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / root / "vh"))
    _write(tmp_path / root / "vh" / "auth.json")
    for name in ("a.txt", "sub/b.txt", "vh/c.txt"):
        _write(tmp_path / root / name)
    found = _search(root, cwd=tmp_path, output_mode="files_only")
    assert {os.path.normpath(tmp_path / path) for path in found["files"]} == {
        str(tmp_path / root / name) for name in ("a.txt", "sub/b.txt", "vh/c.txt")}
    listed = _search(root, cwd=tmp_path, pattern="*", target="files")
    assert {os.path.normpath(path) for path in listed["files"]} == {
        f"{root}/{name}" for name in ("a.txt", "sub", "sub/b.txt", "vh", "vh/c.txt")}
    assert not refused_rows


@pytest.mark.parametrize("file_glob", [None, "*.none"])  # with no file to search, find runs no grep
def test_a_pattern_the_engine_cannot_read_is_an_error_not_an_empty_answer(tmp_path, ops, file_glob):
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt")
    reply = _search(tmp_path, pattern="zzz(", file_glob=file_glob)
    assert "not a regular expression" in reply.get("error", "") and "complete" not in reply


def test_a_warning_of_find_is_no_error(tmp_path, ops):
    """``find: warning: -path home// will not match anything because it ends with /``"""
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt")
    reply = _search(f"{tmp_path}/home//", pattern="absent")
    assert reply["total_count"] == 0 and "error" not in reply and "error(s)" not in reply.get("warning", "")


@pytest.mark.parametrize("lane", ["grep"], indirect=True)
@pytest.mark.parametrize("found", [True, False])
def test_an_error_of_grep_is_reported_when_find_runs_it(tmp_path, monkeypatch, ops, found):
    """find ends 1 whatever grep ended with."""
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "home" / "mine.txt", "needle\n" if found else "nothing\n")
    real = shutil.which("grep")
    shim = _write(tmp_path / "bin" / "grep", "#!/bin/sh\n" + f'"{real}" "$@"\n[ "$1" != -nHE ] || {{ echo "grep: x: Input/output error" >&2; exit 2; }}\n')
    shim.chmod(0o755)
    monkeypatch.setitem(ops.shell.env.env, "PATH", f"{shim.parent}:{os.environ['PATH']}")
    ops.shell.run(f"export PATH={shim.parent}:$PATH")
    reply = _search(tmp_path / "home")
    assert ("1 error(s)" in reply["warning"] and reply["total_count"] == 1) if found else "reported an error" in reply["error"]


@pytest.mark.parametrize("limit,sorted_here", [(3, 20_000), (7, 20_000), (7, 5)])
def test_pages_of_file_names_hold_every_name_once(tmp_path, monkeypatch, ops, limit, sorted_here):
    """rg's threads print in another order each time. A list of more than ``_SORTED_HERE`` names is sorted by rg."""
    monkeypatch.setattr(file_search, "_SORTED_HERE", sorted_here, raising=False)
    rnd = random.Random(limit)
    names = set()
    for _ in range(40):
        path = _write(tmp_path / "work" / rnd.choice(["a", "a.b", "a-b", "B", "a/c", "zz/deep/er", "."]) / f"{rnd.randint(0, 999)}.txt")
        names |= {str(path), *(str(parent) for parent in path.parents if (tmp_path / "work") in parent.parents)}
    pages = []
    for offset in range(0, len(names) + limit, limit):
        reply = json.loads(search_tool(pattern="*", target="files", path=str(tmp_path / "work"), limit=limit, offset=offset, task_id=f"t-page-{offset}"))
        pages += reply.get("files", [])
        if not reply.get("truncated"):
            break
    assert sorted(pages) == sorted(names)


def test_an_engine_run_leaves_the_last_second(tmp_path, monkeypatch, ops):
    """With 3 s left, a search that needs 58.5 s lost its rows; with none, no row of a cut run could be checked."""
    _write(tmp_path / "work" / "a.txt")
    for module in (file_search, refused):  # a busy host takes no time off it
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    given = []
    real, native = ops.shell.run, ops.searcher._run_rg_native

    def run(command, *args, **options):
        if "printf '\\000'" in command or options.get("stdin_data"):
            given.append(options["timeout"])
        return real(command, *args, **options)

    monkeypatch.setattr(ops.shell, "run", run)
    monkeypatch.setattr(ops.searcher, "_run_rg_native",
                        lambda words, fetch, timeout, **options: given.append(timeout) or native(words, fetch, timeout, **options))
    _search(tmp_path / "work", pattern="needle")
    assert given[0] == 59


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_an_rg_that_does_not_end_at_once_leaves_time_for_its_rows(tmp_path, monkeypatch, ops):
    """The second between TERM and KILL was the whole reserve: no row was checked, and the reply was empty."""
    path = _write(tmp_path / "work" / "a.txt")
    shim = _write(tmp_path / "bin" / "rg", f"#!/bin/sh\ntrap '' TERM\nprintf '%s\\0' '{path}'\nsleep 30\nsleep 30\n")
    shim.chmod(0o755)
    grace = []
    real = file_search._kill_process_group_posix
    monkeypatch.setattr(file_search, "_kill_process_group_posix",
                        lambda proc, term_grace_s=1.0: grace.append(term_grace_s) or real(proc, term_grace_s))
    result = ops.searcher._run_rg_native([str(shim)], 50, timeout=1.5, merge_stderr=True, nul=True)
    assert result.exit_code == 124 and str(path) in result.stdout
    assert grace[0] <= refused._CHECK_SECONDS / 2


@pytest.mark.parametrize("long_command", [30_000, 0])
def test_a_nul_is_refused_before_any_engine_runs(tmp_path, monkeypatch, ops, long_command):
    """bash drops a NUL from its stdin: ``nee\\0dle`` was searched as ``needle`` once the command was a long one."""
    monkeypatch.setattr(refused, "_LONG_COMMAND", long_command)
    _write(tmp_path / "work" / "a.txt")
    for options in ({"pattern": "nee\0dle"}, {"file_glob": "*.t\0xt"}, {"pattern": "*.t\0xt", "target": "files"}):
        assert _search(tmp_path / "work", **options) == {"error": "embedded null byte"}
    assert "embedded null" in _search(f"{tmp_path}/wo\0rk")["error"]
    with pytest.raises(ValueError, match="embedded null byte"):
        ops.search("needle", path=f"{tmp_path}/wo\0rk")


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


@pytest.mark.skipif(sys.platform != "linux", reason="needs file names that differ in case only")
@pytest.mark.parametrize("host_fs", [True, False])
@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_an_ordinary_file_in_capitals_is_found_beside_the_cut_name(tmp_path, monkeypatch, ops, host_fs):
    """From ``.env``, rg reads ``.PRODUCTION`` there as it reads ``.env.PRODUCTION`` beside it."""
    ordinary = _write(tmp_path / "work" / ".env" / ".PRODUCTION", "needle\n")
    spelling = next(cut for cut in map(lambda s: s[4:], refused._refused_spellings()) if "".join(c[-1] for c in cut) == ".production")
    monkeypatch.setattr(type(ops.shell), "host_fs", host_fs)
    there = refused._files_in(ops.shell, str(ordinary.parent), [spelling, (".", "Qq")])
    assert there == [True, False]
    assert spelling not in refused._cut_spellings(ops.shell, [str(ordinary.parent)])
    ordinary.unlink()
    assert spelling in refused._cut_spellings(ops.shell, [str(ordinary.parent)])


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
@pytest.mark.parametrize("name", [".production", ".PRODUCTION"])
@pytest.mark.parametrize("unknown", ["a link to itself", "the folder"])
def test_an_ordinary_file_is_found_when_a_look_beside_it_fails(tmp_path, monkeypatch, ops, name, unknown):
    """What cannot be told may be there: a link to itself made every name of the folder count as absent."""
    folder = tmp_path / "work" / ".env"
    ordinary = _write(folder / name)
    if unknown == "the folder":
        def fail(path="."):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(refused, "os", SimpleNamespace(**{**vars(os), "scandir": fail, "listdir": fail}))
    else:
        (folder / "loop").symlink_to("loop")
    assert _search(tmp_path / "work", cwd=folder, file_glob="*", output_mode="files_only").get("files") == [str(ordinary)]


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_no_second_walk_starts_in_the_time_kept_for_the_checks(tmp_path, monkeypatch, ops):
    monkeypatch.setattr(file_search, "_SORTED_HERE", 5)
    for n in range(8):
        _write(tmp_path / "work" / f"{n}.txt", "x\n")
    now, walks = [0.0], []
    for module in (file_search, refused):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    real = ops.searcher._run_rg_rows

    def run(words, *args, **options):
        walks.append(words[0])
        rows = real(words, *args, **options)
        now[0] = 59.2  # of 60, and the last one is kept
        return rows

    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    reply = _search(tmp_path / "work", pattern="*.txt", target="files", limit=2)
    assert len(walks) == 1 and len(reply["files"]) == 2
    assert reply["truncated"] and reply["limit_reason"] == "search_timeout"


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_long_list_from_several_roots_starts_with_the_first_path(tmp_path, monkeypatch, ops):
    monkeypatch.setattr(file_search, "_SORTED_HERE", 5)
    for root in "za":
        for n in range(8):
            _write(tmp_path / "work" / root / f"{n}.txt", "x\n")
    reply = _search(f"{tmp_path}/work/z,{tmp_path}/work/a", pattern="*.txt", target="files", limit=2)
    assert reply["files"] == [str(tmp_path / "work" / "a" / f"{n}.txt") for n in (0, 1)]


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_newest_first_holds_below_a_root_that_starts_with_a_dash(tmp_path, ops):
    old = _write(tmp_path / "-work" / "old.txt", "x\n")
    new = tmp_path / "-work" / "newdir"
    new.mkdir()
    os.utime(old, (1_000_000_000, 1_000_000_000))
    files = _search("-work", cwd=tmp_path, pattern="*", target="files", order="modified", limit=1)["files"]
    assert [os.path.basename(name) for name in files] == ["newdir"]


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


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_the_hidden_files_note_costs_the_same_beside_refused_matches(tmp_path, monkeypatch, ops):
    """It has 2 s: what it does in them, rows to check included, must not depend on what a refused file holds."""
    for name in ("a.txt", "b.txt", ".hid.txt"):
        _write(tmp_path / "work" / name, "needle\n" * 3)
    work = []
    real = ops.searcher._run_rg_rows

    def run(words, fetch, timeout, **options):
        rows = real(words, fetch, timeout, **options)
        work.append((fetch, sorted(rows.text.split("\n"))))
        return rows

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "work" / "home"))
    monkeypatch.setattr(ops.searcher, "_run_rg_rows", run)
    for module in (file_search, refused):  # a busy host does not use the 2 s up
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(file_search, "engine_seconds", lambda deadline, limit: 60)
    seen = []
    for word in ("nothing\n", "needle\n"):
        for i in range(1100):  # more than the note reads at first
            _write(tmp_path / "work" / "home" / "vault" / f"{i}.txt", word)
        for name in (".env", "sub/.env.local", ".ENV.test"):
            _write(tmp_path / "work" / name, word)
        work.clear()
        reply = _search(tmp_path / "work", output_mode="count", limit=1)
        assert ".hid.txt" in reply["warning"]
        seen.append(work[1:])
    assert seen[0] == seen[1] and seen[0]
