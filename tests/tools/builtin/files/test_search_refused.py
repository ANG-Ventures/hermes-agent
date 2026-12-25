"""What search_files leaves out because the read rules refuse it: all of it, before an engine reads it, however
the search root or a file name is spelled, and nothing else (t_ed480ab5)."""

import json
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


def _follow(tmp_path, monkeypatch, flag="--follow") -> None:
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(_write(tmp_path / "ripgreprc", f"# mine\n{flag}\n--sort=path\n")))


@pytest.mark.parametrize("limit", [2, 50])
def test_a_refused_file_behind_a_followed_link_changes_no_count(tmp_path, monkeypatch, ops, refused_rows, limit):
    _follow(tmp_path, monkeypatch)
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
    assert not refused_rows


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_refused_matches_behind_a_link_do_not_hide_the_unreadable_file_warning(tmp_path, monkeypatch, ops, refused_rows):
    """A link into a hidden home, a full page and a file nobody may open: the refused rows filled the page and
    stopped rg before it came to that file (seed 209 of the twin-tree sweep: 53 of 60 runs)."""
    home = tmp_path / "top" / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _follow(tmp_path, monkeypatch)
    _write(home / "a.txt")
    (tmp_path / "top" / "link").symlink_to(home)
    _write(home / "zz" / "lock.txt").chmod(0)
    _write(home / "zz" / "last.txt")
    replies = []
    for word in ("nothing\n", "needle\n"):
        for i in range(3):
            _write(home / "vault" / f"secret{i}.txt", word * 20_000)
        replies.append(_search(tmp_path / "top", limit=1))
    assert not refused_rows
    assert replies[0] == replies[1] and "Skipped 1 unreadable" in replies[1]["warning"]


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
@pytest.mark.parametrize("flag", ["--follow", "-SL"])
@pytest.mark.parametrize("root", ["{}", "{}//", ".", "../work"])
def test_only_refused_files_are_left_out_behind_followed_links(tmp_path, monkeypatch, ops, refused_rows, flag, root):
    """Every way a link can lead to a refused file; what else is behind a link is found."""
    _follow(tmp_path, monkeypatch, flag)
    home, work, far = tmp_path / "home", tmp_path / "work", tmp_path / "far"
    for path in (home / "auth.json", home / "vault" / "deep" / "s.txt", home / "profiles" / "p" / "auth.json", far / ".env",
                 home / "mine.txt", home / "proxy_token" / "lib" / "mine.txt", far / "sub" / "mine.txt", work / "mine.txt"):
        _write(path)
    for link, target in {
            "home": home, "a/b/home": home, "vault": home / "vault", "deep": home / "vault" / "deep", "key.txt": home / "auth.json",
            "settings.txt": far / ".env", "far": far, "folder": home / "proxy_token", "w[i]ld {x}": home,
            "gone": tmp_path / "nothing", "self": work / "self"}.items():
        (work / link).parent.mkdir(parents=True, exist_ok=True)
        (work / link).symlink_to(target)
    (far / "sub" / "on").symlink_to(home)
    (far / "back").symlink_to(work)
    (home / "in").symlink_to(home / "vault")
    for target, pattern in (("content", "needle"), ("files", "*.txt")):
        if target == "files":  # a file-name search fails on a link to nothing and on a loop
            (work / "gone").unlink()
            (work / "self").unlink()
            (far / "back").unlink()
        reply = _search(root.format(work), cwd=work, output_mode="files_only", limit=500, target=target, pattern=pattern)
        found = {os.path.normpath(os.path.join(work, path)) for path in reply["files"]}
        for path in ("mine.txt", "home/mine.txt", "a/b/home/mine.txt", "far/sub/mine.txt", "far/sub/on/mine.txt", "folder/lib/mine.txt",
                     "w[i]ld {x}/mine.txt", "home/proxy_token/lib/mine.txt"):
            assert str(work / path) in found, path
        assert not refused_rows


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
@pytest.mark.parametrize("linked", ["projectdocs", "project/docs"])
def test_a_link_beside_the_working_directory_hides_no_file_in_it(tmp_path, monkeypatch, ops, linked):
    """rg takes its directory off a path as bytes: from ``project``, ``projectdocs/a`` and ``project/docs/a`` are one."""
    _follow(tmp_path, monkeypatch)
    readable = {"projectdocs": "project/docs", "project/docs": "projectdocs"}[linked]
    _write(tmp_path / "ws" / readable / "note.txt")
    _write(tmp_path / "far" / ".env")
    (tmp_path / "ws" / "project").mkdir(exist_ok=True)
    (tmp_path / "ws" / linked).mkdir()
    (tmp_path / "ws" / linked / "note.txt").symlink_to(tmp_path / "far" / ".env")
    reply = _search(tmp_path / "ws", cwd=tmp_path / "ws" / "project", output_mode="files_only")
    assert reply["files"] == [str(tmp_path / "ws" / readable / "note.txt")]


@pytest.mark.parametrize("lane", ["native", "shell"], indirect=True)
def test_a_readable_file_linked_from_a_refused_folder_is_found_behind_a_link(tmp_path, monkeypatch, ops, refused_rows):
    _follow(tmp_path, monkeypatch)
    vault, work = tmp_path / "home" / "vault", tmp_path / "work"
    _write(tmp_path / "docs" / "manual.txt")
    for name in ("s.txt", "a/s.txt", "a/b/s.txt", "c/s.txt"):
        _write(vault / name)
    (vault / "manual.txt").symlink_to(tmp_path / "docs" / "manual.txt")
    (vault / "a" / "b" / "docs").symlink_to(tmp_path / "docs")
    (vault / "c" / "gone").symlink_to(tmp_path / "nothing")
    work.mkdir()
    (work / "vault").symlink_to(vault)
    (work / "home").symlink_to(tmp_path / "home")
    reply = _search(work, output_mode="files_only")
    assert reply["files"] == sorted(str(work / place / name) for place in ("vault", "home/vault")
                                    for name in ("manual.txt", "a/b/docs/manual.txt"))
    assert not refused_rows


@pytest.mark.parametrize("lane", ["native"], indirect=True)
def test_links_are_looked_for_only_when_rg_follows_them_and_not_for_long(tmp_path, monkeypatch, ops):
    looked = []
    real = refused.refused_behind_links
    monkeypatch.setattr(refused, "refused_behind_links", lambda *args: looked.append(real(*args)) or looked[-1])
    _write(tmp_path / "home" / "auth.json")
    _write(tmp_path / "work" / "mine.txt")
    (tmp_path / "work" / "link").symlink_to(tmp_path / "home")
    for flag in ("--no-follow", "--glob=!L", "#--follow", "--max-columns=9"):
        _follow(tmp_path, monkeypatch, flag)
        assert _search(tmp_path / "work")["total_count"] == 1
    assert not looked
    _follow(tmp_path, monkeypatch)
    monkeypatch.setattr(refused, "_LINK_SECONDS", 0)
    assert _search(tmp_path / "work")["total_count"] == 1  # the check on every row still leaves auth.json out
    assert looked == [[]]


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
    reply = _search(tmp_path / "work", pattern="*", target="files", limit=200)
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
