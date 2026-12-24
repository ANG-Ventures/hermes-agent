"""Tests for search_files zero-match probes and multi-path recovery."""

import json

import pytest

from tools.file_tools import search_tool


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.py").write_text("TOKEN_ALPHA = 'find_me_value'\nother = 1\n")
    (d / "b.py").write_text("x = compute(TOKEN_ALPHA)\n")
    e = tmp_path / "extra"
    e.mkdir()
    (e / "c.txt").write_text("TOKEN_ALPHA appears here too\n")
    return tmp_path


class TestZeroMatchProbe:

    def test_case_mismatch_hint_names_the_files(self, proj):
        # The probe already ran the -i search; it must hand over the paths,
        # not just a count (issue #80522: hint-only sent weak models into
        # 5-search casing-variant spirals — +6 turns measured on the A/B eval).
        r = json.loads(search_tool("token_alpha", path=str(proj / "proj"), task_id="t-zm"))
        w = r.get("warning", "")
        assert "a.py" in w and "b.py" in w

    def test_regex_metachar_literal_hint(self, proj):
        d = proj / "proj"
        (d / "meta.py").write_text("result = lookup[key+1]\n")
        r = json.loads(search_tool("lookup[key+1]", path=str(d), task_id="t-zm"))
        assert r["total_count"] == 0
        assert "literal match" in r.get("warning", "")
        assert "meta.py" in r.get("warning", "")

    def test_true_zero_match_no_hint(self, proj):
        r = json.loads(search_tool("zzz_totally_absent_zzz", path=str(proj / "proj"), task_id="t-zm"))
        assert r["total_count"] == 0
        assert "warning" not in r

    def test_hidden_only_match_gets_hint(self, proj):
        d = proj / "proj"
        (d / ".secretdir").mkdir()
        (d / ".secretdir" / "conf.cfg").write_text("HIDDEN_ONLY_TOKEN = true\n")
        r = json.loads(search_tool("HIDDEN_ONLY_TOKEN", path=str(d), task_id="t-zm"))
        assert r["total_count"] == 0
        assert "hidden or gitignored" in r.get("warning", "")
        # Same class as the casing probe: the path must be in the hint.
        assert "conf.cfg" in r.get("warning", "")

    def test_hidden_probe_prunes_dependency_trees_and_keeps_local_ignored(self, proj):
        d = proj / "proj"
        dependency = d / "node_modules" / "package" / ".hidden"
        dependency.mkdir(parents=True)
        dependency_file = dependency / "dependency.js"
        dependency_file.write_text("BOUNDED_HIDDEN_TOKEN = true\n")
        local = d / ".project-local"
        local.mkdir()
        local_file = local / "settings.cfg"
        local_file.write_text("BOUNDED_HIDDEN_TOKEN = true\n")
        (d / ".gitignore").write_text("node_modules/\n.project-local/\n")

        r = json.loads(search_tool("BOUNDED_HIDDEN_TOKEN", path=str(d), task_id="t-zm-pruned-hidden"))
        warning = r.get("warning", "")

        assert r["total_count"] == 0
        assert "hidden or gitignored" in warning
        assert local_file.name in warning
        assert dependency_file.name not in warning

    def test_hidden_probe_prunes_explicit_dependency_root(self, proj):
        d = proj / "proj"
        dependency = d / "node_modules" / "package" / ".hidden"
        dependency.mkdir(parents=True)
        (dependency / "dependency.js").write_text("EXPLICIT_ROOT_TOKEN = true\n")
        (d / ".gitignore").write_text("node_modules/\n")

        r = json.loads(search_tool(
            "EXPLICIT_ROOT_TOKEN",
            path=str(d / "node_modules"),
            task_id="t-zm-explicit-pruned-root",
        ))

        assert r["total_count"] == 0
        assert "warning" not in r


    def test_matching_search_unaffected(self, proj):
        r = json.loads(search_tool("TOKEN_ALPHA", path=str(proj / "proj"), task_id="t-zm"))
        assert r["total_count"] >= 2
        assert "warning" not in r


class TestMultiPathRecovery:
    def test_two_existing_paths_merged(self, proj):
        p = f"{proj / 'proj'} {proj / 'extra'}"
        r = json.loads(search_tool("TOKEN_ALPHA", path=p, task_id="t-mp"))
        assert "error" not in r
        assert r["total_count"] >= 3
        blob = json.dumps(r)
        assert "a.py" in blob and "c.txt" in blob
        assert "2 entries" in r.get("warning", "") or "searched 2" in r.get("warning", "")

    def test_missing_path_skipped_with_note(self, proj):
        p = f"{proj / 'proj'} {proj / 'nonexistent_dir'}"
        r = json.loads(search_tool("TOKEN_ALPHA", path=p, task_id="t-mp"))
        assert "error" not in r
        assert r["total_count"] >= 2
        assert "skipped missing" in r.get("warning", "")

    def test_comma_separated_paths(self, proj):
        p = f"{proj / 'proj'},{proj / 'extra'}"
        r = json.loads(search_tool("TOKEN_ALPHA", path=p, task_id="t-mp"))
        assert "error" not in r
        assert r["total_count"] >= 3

    def test_all_missing_still_errors(self, proj):
        p = f"{proj / 'gone1'} {proj / 'gone2'}"
        r = json.loads(search_tool("TOKEN_ALPHA", path=p, task_id="t-mp"))
        assert "error" in r

    def test_single_missing_path_keeps_similar_hint(self, proj):
        # single-path miss must keep the existing "Similar paths" behavior
        r = json.loads(search_tool("TOKEN_ALPHA", path=str(proj / "pro"), task_id="t-mp"))
        assert "error" in r

    def test_files_target_multi_path(self, proj):
        p = f"{proj / 'proj'} {proj / 'extra'}"
        r = json.loads(search_tool("*.py", path=p, target="files", task_id="t-mp"))
        assert "error" not in r
        blob = json.dumps(r)
        assert "a.py" in blob


class TestIgnoredMatchNote:
    """A search that found something still says which matching files .gitignore hid (t_988a689b)."""

    @pytest.fixture
    def catch_all(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        repo = tmp_path / "repo"
        for name in ("seen/a.py", "seen/gone.txt", "dark/b.txt", "skipped/c.py", "node_modules/d.py"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("NOTE_TOKEN = 1\n")
        (repo / ".git").mkdir()
        (repo / ".gitignore").write_text("*\n!*/\n!*.py\n")
        (repo / ".rgignore").write_text("skipped/\n")
        return repo

    @pytest.mark.parametrize("output_mode", ["content", "files_only", "count"])
    @pytest.mark.parametrize("limit", [50, 1])  # 1: the answer is cut, so the visible set needs its own run
    def test_partial_answer_names_only_the_gitignored_files(self, catch_all, output_mode, limit):
        r = json.loads(search_tool("NOTE_TOKEN", path=str(catch_all), output_mode=output_mode, limit=limit,
                                   task_id=f"t-ig-{output_mode}-{limit}"))
        w = r.get("warning", "")
        assert r["total_count"] >= 1
        assert "more files match" in w and "gone.txt" in w and "b.txt" in w
        # visible, skipped by .rgignore on purpose, pruned dependency tree
        assert not any(name in w for name in ("a.py", "c.py", "d.py"))

    def test_merged_folders_keep_each_folders_note(self, catch_all):
        r = json.loads(search_tool("NOTE_TOKEN", path=f"{catch_all / 'seen'} {catch_all / 'dark'}", task_id="t-ig-mp"))
        w = r.get("warning", "")
        assert r["total_count"] == 1
        assert "searched 2" in w
        assert f"[{catch_all / 'seen'}] Incomplete" in w and "gone.txt" in w
        assert f"[{catch_all / 'dark'}] 0 matches in visible files" in w and "b.txt" in w

    @pytest.mark.parametrize("roots", [("seen",), ("dark",), ("seen", "dark")])  # partial, zero-match, merged
    def test_no_note_names_or_counts_a_file_the_read_rules_refuse(self, catch_all, roots):
        for name in ("seen/gone.txt", "dark/b.txt"):
            (catch_all / name).unlink()
        for root in ("seen", "dark"):
            (catch_all / root / ".env").write_text("NOTE_TOKEN = 1\n")
        r = json.loads(search_tool("NOTE_TOKEN", path=",".join(str(catch_all / x) for x in roots),
                                   task_id="t-ig-env-" + "-".join(roots)))
        assert r["total_count"] == ("seen" in roots)
        w = r.get("warning", "")
        assert ".env" not in w and "match" not in w

    @staticmethod
    def _warnings(refused, text, pattern, task, path):
        """The warning when ``pattern`` is in the refused files, and when it is not."""
        out = []
        for hit in (True, False):
            for f in refused:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(text if hit else "nothing here\n")
            out.append(json.loads(search_tool(pattern, path=str(path), task_id=f"{task}-{hit}")).get("warning", ""))
        return out

    @pytest.mark.parametrize("pattern", ["NOTE_TOKEN", "note_token", "NOTE_TOKEN = [0-9]"])
    @pytest.mark.parametrize("root", ["seen", "dark"])  # partial, zero-match
    @pytest.mark.parametrize("copies", [1, 60])  # 60: more refused files than a zero-match probe keeps lines
    def test_the_note_is_the_same_whether_or_not_a_refused_file_matches(self, catch_all, pattern, root, copies):
        for i in range(10):
            (catch_all / root / f"q{i}").mkdir()
            (catch_all / root / f"q{i}" / "x.txt").write_text("NOTE_TOKEN = 1\n")
        refused = [catch_all / root / f"p{i}" / ".env" for i in range(copies)]
        hit, miss = self._warnings(refused, "NOTE_TOKEN = 1\n", pattern, f"t-ig-same-{pattern}-{root}-{copies}",
                                   catch_all / root)
        assert hit == miss and ".env" not in hit

    def test_a_single_refused_file_in_a_path_list_is_not_confirmed(self, catch_all):
        # For one file rg prints a bare count with no name, so there was no path to check.
        env = catch_all / "seen" / ".env"
        hit, miss = self._warnings([env], "FAKEKEY_A = 1\n", "^fakekey_a", "t-ig-single",
                                   f"{env},{catch_all / 'seen' / 'a.py'}")
        assert hit == miss and "case-insensitive" not in hit

    @pytest.mark.parametrize("pattern", ["NOTE_TOKEN", "note_token"])
    def test_a_refused_file_reached_through_a_link_and_dotdot_is_not_named(self, tmp_path, monkeypatch, pattern):
        home, work = tmp_path / ".hermes", tmp_path / "work"
        (home / "skills").mkdir(parents=True)
        work.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        (work / "lnk").symlink_to(home / "skills")
        (work / "a.py").write_text("other = 1\n")
        (home / ".gitignore").write_text("auth.json\n")
        (home / ".git").mkdir()
        for path in (f"{work}/lnk/../auth.json,{work}/a.py", f"{work}/lnk/..,{work}/a.py"):
            hit, miss = self._warnings([home / "auth.json"], "NOTE_TOKEN = 1\n", pattern, f"t-ig-lnk-{pattern}-{path}", path)
            assert hit == miss and "match" not in hit

    @pytest.fixture(params=["native", "shell"])
    def transport(self, request, monkeypatch):
        """Run rg directly (local POSIX), or through the backend's shell as remote backends do."""
        if request.param == "shell":
            monkeypatch.setattr("tools.file_operations.ShellFileOperations._native_read_enabled", lambda self: False)
        return request.param

    @pytest.mark.parametrize("sep", ["\u2028", "\n", "\r"], ids=["u2028", "newline", "cr"])
    @pytest.mark.parametrize("home, roots, pattern", [
        ("seen", "seen", "NOTE_TOKEN"), ("dark", "dark", "NOTE_TOKEN"), ("dark", "seen,dark", "NOTE_TOKEN"),
        ("dark", "dark/.hermes", "note_token"), ("dark", "dark/.hermes", "NOTE_TOKEN = [1]("),
    ], ids=["partial", "zero-match", "merged", "zero-match-case", "zero-match-literal"])
    def test_a_refused_file_with_a_line_break_in_its_name_is_not_named(
            self, catch_all, monkeypatch, transport, sep, home, roots, pattern):
        """Split at the break, the tail of the name was checked as a path of its own, and passed."""
        vault = catch_all / home / ".hermes" / "vault"
        monkeypatch.setenv("HERMES_HOME", str(vault.parent))
        hit, miss = self._warnings(
            [vault / f"draft{sep}report.txt", vault / f"x{sep}y" / "tail.txt"], "NOTE_TOKEN = 1 NOTE_TOKEN = [1](\n",
            pattern, f"t-ig-sep-{transport}-{ord(sep)}-{home}-{roots}-{pattern}",
            ",".join(str(catch_all / root) for root in roots.split(",")))
        assert hit == miss and "report.txt" not in hit and "tail.txt" not in hit

    @pytest.mark.parametrize("option", ["--color=always", "--pretty", "--path-separator=|"])
    @pytest.mark.parametrize("root, name, pattern", [
        ("seen", "report.txt", "NOTE_TOKEN"), ("dark", "report.txt", "NOTE_TOKEN"),
        ("dark/.hermes", "report.py", "note_token"),  # the case probe lists visible files only
    ], ids=["partial", "zero-match", "zero-match-case"])
    def test_a_users_ripgrep_config_does_not_get_a_refused_file_named(
            self, catch_all, monkeypatch, transport, option, root, name, pattern):
        """Color codes or another separator in a hint path made the read check miss it."""
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        config = catch_all.parent / "ripgreprc"
        config.write_text(option + "\n")
        monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
        vault = catch_all / root.partition("/")[0] / ".hermes" / "vault"
        vault.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(vault.parent))
        # An environment of its own: the session search_tool shares would keep the variable for later tests.
        ops, warnings = ShellFileOperations(LocalEnvironment(str(catch_all))), []
        for text in ("NOTE_TOKEN = 1\n", "nothing here\n"):
            (vault / name).write_text(text)
            warnings.append(ops.search(pattern, path=str(catch_all / root), target="content").warning or "")
        assert warnings[0] == warnings[1] and name not in warnings[0]

    @pytest.mark.parametrize("sep", ["\u2028", "\n", "\r"], ids=["u2028", "newline", "cr"])
    @pytest.mark.parametrize("root", ["seen", "dark"])
    def test_an_allowed_file_with_a_line_break_in_its_name_is_named_whole(self, catch_all, transport, sep, root):
        name = catch_all / root / f"draft{sep}5{sep}report.txt"
        name.write_text("NOTE_TOKEN = 1\n")
        w = json.loads(search_tool("NOTE_TOKEN", path=str(catch_all / root),
                                   task_id=f"t-ig-whole-{transport}-{root}-{ord(sep)}"))["warning"]
        assert str(name) in w and w.count("draft") == 1

    def test_the_file_bound_holds_when_names_are_nul_separated(self, catch_all, transport):
        from tools.file_tools import _get_file_ops

        for i in range(9):
            (catch_all / "dark" / f"a\n{i}.txt").write_text("NOTE_TOKEN = 1\n")
        ops = _get_file_ops(task_id=f"t-ig-bound-{transport}")
        for mode in ("--files-with-matches", "--count-matches --with-filename"):
            words = ["rg", *mode.split(), "--no-ignore", "NOTE_TOKEN", str(catch_all / "dark")]
            for limit, kept in ((4, 4), (10, 10), (50, 10)):
                paths, _code = ops._rg_hint_paths(words, limit, timeout=30)
                assert len(paths) == kept and {str(p) for p in (catch_all / "dark").iterdir()} >= set(paths)

    @pytest.mark.parametrize("prefix", ["echo motd", "set -x", "BASH_XTRACEFD=1; set -x"])
    def test_what_the_backends_shell_prints_does_not_join_a_refused_path(self, catch_all, monkeypatch, prefix):
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        monkeypatch.setenv("HERMES_HOME", str(catch_all / ".hermes"))
        (catch_all / ".hermes" / "vault").mkdir(parents=True)
        (catch_all / ".hermes" / "vault" / "x.py").write_text("NOTE_TOKEN = 1\n")
        inner = LocalEnvironment(str(catch_all))

        class Noisy:
            cwd, is_local = str(catch_all), False

            def execute(self, command, **kwargs):
                return inner.execute(f"{prefix}; {command}", **kwargs)

        ops = ShellFileOperations(Noisy())
        ops._rg_resolution_cache["rg"] = "rg"
        assert ops._zero_match_probe("note_token", str(catch_all / "seen"), None)
        assert not ops._zero_match_probe("note_token", str(catch_all / ".hermes" / "vault"), None)

    @pytest.mark.parametrize("output_mode", ["content", "files_only", "count"])
    def test_visible_files_with_odd_names_or_bytes_are_not_called_hidden(self, tmp_path, monkeypatch, output_mode):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        repo = tmp_path / "repo"
        repo.mkdir()
        for name in ("plain.py", "my file.py", "x:12:y.py"):
            (repo / name).write_text("NOTE_TOKEN = 1\n")
        (repo / "late_nul.py").write_bytes(b"NOTE_TOKEN = 1\n" + b"x" * 200_000 + b"\n\0\n")
        r = json.loads(search_tool("NOTE_TOKEN", path=str(repo), output_mode=output_mode,
                                   task_id=f"t-ig-odd-{output_mode}"))
        assert r["total_count"] >= 1 and "Incomplete" not in r.get("warning", "")

    @pytest.mark.parametrize("root", ["seen", "dark"])
    def test_more_than_five_files_name_five_and_no_number(self, catch_all, root):
        for i in range(8):
            (catch_all / root / f"f{i}.txt").write_text("NOTE_TOKEN = 1\n")
        w = json.loads(search_tool("NOTE_TOKEN", path=str(catch_all / root), task_id=f"t-ig-five-{root}"))["warning"]
        assert w.count(".txt") == 5 and "(and more)" in w and " 8" not in w and " 9" not in w

    @pytest.mark.parametrize("root", ["home/u", "home", "link"])
    def test_no_note_at_the_local_home_or_above_it_or_through_a_link(self, tmp_path, monkeypatch, root):
        home = tmp_path / "home" / "u"
        home.mkdir(parents=True)
        for name in ("a.py", ".netrc"):
            (home / name).write_text("NOTE_TOKEN = 1\n")
        (tmp_path / "link").symlink_to(home)
        monkeypatch.setattr("tools.file_operations._HOME", str(home))
        r = json.loads(search_tool("NOTE_TOKEN", path=str(tmp_path / root), task_id=f"t-ig-home-{root}"))
        assert r["total_count"] == 1 and "warning" not in r

    @pytest.mark.parametrize("mode", ["profile", "isolated", "auto", "real"])
    @pytest.mark.parametrize("root, noted", [("vh/home", False), ("vh", False), ("link", False), ("vh/home/repo", True)])
    def test_no_note_at_the_profile_home_in_any_home_mode(self, tmp_path, monkeypatch, mode, root, noted):
        from tools.environments.local import _make_run_env

        home = tmp_path / "vh" / "home"
        (home / "repo").mkdir(parents=True)
        for name in ("a.py", ".netrc", "repo/a.py", "repo/.hidden"):
            (home / name).write_text("NOTE_TOKEN = 1\n")
        (tmp_path / "link").symlink_to(home)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "vh"))
        monkeypatch.setenv("TERMINAL_HOME_MODE", mode)
        assert (_make_run_env({}).get("HOME") == str(home)) is (mode in ("profile", "isolated"))
        r = json.loads(search_tool("NOTE_TOKEN", path=str(tmp_path / root), task_id=f"t-ig-ph-{mode}-{root}"))
        assert r["total_count"] >= 1
        assert ("Incomplete" in r.get("warning", "")) is noted and ".netrc" not in r.get("warning", "")

    @pytest.mark.parametrize("home, root, noted", [("own", "own", False), ("own", "own/repo", True), ("", "own", True)])
    def test_no_note_at_a_home_the_terminal_session_exported(self, tmp_path, home, root, noted):
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        (tmp_path / "own" / "repo").mkdir(parents=True)
        for name in ("a.py", ".netrc", "repo/a.py", "repo/.hidden"):
            (tmp_path / "own" / name).write_text("NOTE_TOKEN = 1\n")
        env = LocalEnvironment(str(tmp_path))
        env.execute(f"export HOME='{home and tmp_path / home}'")
        r = ShellFileOperations(env).search("NOTE_TOKEN", path=str(tmp_path / root), target="content")
        assert r.total_count >= 1 and ("Incomplete" in (r.warning or "")) is noted

    @pytest.mark.parametrize("root, noted", [("home/u", False), ("home", False), ("home/u/repo", True)])
    def test_no_note_at_a_remote_users_home(self, tmp_path, root, noted):
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        home = tmp_path / "home" / "u"
        (home / "repo").mkdir(parents=True)
        for name in ("a.py", ".netrc", "repo/a.py", "repo/.hidden"):
            (home / name).write_text("NOTE_TOKEN = 1\n")
        inner = LocalEnvironment(str(tmp_path))

        class Remote:  # a backend that is not LocalEnvironment, whose user's home is ``home``
            cwd, is_local = str(tmp_path), False

            def execute(self, command, **kwargs):
                return inner.execute(f"export HOME={home}; {command}", **kwargs)

        r = ShellFileOperations(Remote()).search("NOTE_TOKEN", path=str(tmp_path / root), target="content")
        assert r.total_count >= 1
        assert ("Incomplete" in (r.warning or "")) is noted

    def test_a_cut_answer_with_too_many_visible_files_stops_after_one_extra_run(self, catch_all, monkeypatch):
        from tools.file_tools import _get_file_ops

        monkeypatch.setattr("tools.file_operations_search._IGNORED_NOTE_MAX_FILES", 1)
        ops = _get_file_ops(task_id="t-ig-cut")
        runs, real = [], ops._rg_hint_paths
        monkeypatch.setattr(ops, "_rg_hint_paths", lambda words, *a, **k: runs.append(words) or real(words, *a, **k))
        r = ops.search("NOTE_TOKEN", path=str(catch_all), target="content", limit=1)
        assert r.total_count >= 1 and not r.warning
        assert len([w for w in runs if "--files-with-matches" in w]) == 1


class TestZeroMatchProbeEngineParity:
    """The hint must be attached on BOTH search engines' code paths.

    The probe block originally lived inline after the grep call. Three minutes
    later a separate commit (auto-multiline) added an early ``return result`` to
    the ripgrep branch, which orphaned the block: the entire zero-match
    steering tier was unreachable for every user with rg installed, while the
    feature's own tests reported the absence as a plain assertion failure.
    Fixed in 794d6c434e; these tests pin the wiring per engine so a future
    early return can't silently orphan it again.

    The probe itself shells out to rg (by design: bounded, count-only), so a
    grep-only host gets no hints even with correct wiring. The probe is
    therefore stubbed to a sentinel here — this isolates the *wiring* rather
    than the probe's own dependency, and a naive parity test asserting real
    hint text would fail on the grep leg for an unrelated reason.
    """

    @pytest.mark.parametrize("engine", ["rg", "grep"])
    def test_hint_is_attached_on_each_search_engine(self, proj, monkeypatch, engine):
        from tools.file_tools import _get_file_ops

        ops = _get_file_ops(task_id=f"t-parity-{engine}")
        if not ops._has_command(engine):
            pytest.skip(f"{engine} not installed")
        real = ops._has_command

        def only(cmd, _real=real, _keep=engine):
            # Forces which engine `search` picks; other lookups pass through.
            if cmd in ("rg", "grep"):
                return _real(cmd) if cmd == _keep else False
            return _real(cmd)

        monkeypatch.setattr(ops, "_has_command", only)
        monkeypatch.setattr(ops, "_zero_match_probe", lambda *a, **k: "SENTINEL_HINT")
        r = ops.search("token_alpha", path=str(proj / "proj"), target="content")
        assert r.total_count == 0
        assert "SENTINEL_HINT" in (r.warning or ""), (
            f"zero-match hint not wired on the {engine} path: warning={r.warning!r}"
        )

    def test_hint_not_attached_when_matches_exist(self, proj, monkeypatch):
        from tools.file_tools import _get_file_ops

        ops = _get_file_ops(task_id="t-parity-hit")
        monkeypatch.setattr(ops, "_zero_match_probe", lambda *a, **k: "SENTINEL_HINT")
        r = ops.search("TOKEN_ALPHA", path=str(proj / "proj"), target="content")
        assert r.total_count > 0
        assert "SENTINEL_HINT" not in (r.warning or "")

    def test_rg_path_still_skips_line_oriented_newline_warning(self, proj):
        """The early return existed to skip a grep-only warning — keep that.

        rg auto-enables --multiline for ``\\n`` patterns, so the line-oriented
        explanation must not be attached on the rg path. A fix that merely
        deleted the early return would regress this.
        """
        from tools.file_tools import _get_file_ops

        ops = _get_file_ops(task_id="t-parity-nl")
        if not ops._has_command("rg"):
            pytest.skip("rg not installed")
        r = ops.search("TOKEN_ALPHA\\nother", path=str(proj / "proj"), target="content")
        assert "line-oriented" not in (r.warning or "")


class TestSymlinkedRootOnTheFilesLane:
    """A symlinked root must be searched on the files lane, on every engine (#116270).

    ``find <link> -type f`` tests the link itself, so a symlinked root listed nothing at
    all - ``total_count: 0``, ``error=None``, no warning, indistinguishable from an empty
    directory - while ``rg --files`` followed the same argument. ``find -H`` follows the
    operand (and only the operand), so both engines answer the same thing, and the
    follow happens inside the command, on the host that owns the link.
    """

    @pytest.fixture
    def linked(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        target = tmp_path / "target"
        target.mkdir()
        (target / "real.md").write_text("TOKEN\n")
        empty = tmp_path / "empty"
        empty.mkdir()
        (tmp_path / "linkdir").symlink_to(target)
        (tmp_path / "link.md").symlink_to(target / "real.md")
        (tmp_path / "emptylink").symlink_to(empty)
        return tmp_path

    @staticmethod
    def _pin_engine(monkeypatch, ops, keep):
        """Force ``keep`` as the engine so a host that also has rg exercises find."""
        real = ops._has_command

        def only(cmd, _real=real, _keep=keep):
            if cmd in ("rg", "grep"):
                return _real(cmd) if cmd == _keep else False
            return _real(cmd)

        monkeypatch.setattr(ops, "_has_command", only)

    @pytest.mark.parametrize("engine", ["find", "rg"])
    @pytest.mark.parametrize("lane", ["linkdir", "link.md"])
    def test_symlinked_root_lists_the_target_files(self, linked, monkeypatch, engine, lane):
        from tools.file_tools import _get_file_ops

        ops = _get_file_ops(task_id=f"t-symlink-files-{engine}-{lane.replace('.', '-')}")
        if not ops._has_command(engine):
            pytest.skip(f"{engine} not installed")
        self._pin_engine(monkeypatch, ops, engine)
        r = ops.search("*.md", path=str(linked / lane), target="files")
        assert r.error is None, r.error
        assert r.total_count >= 1 and any(f.endswith(".md") for f in r.files), (
            f"a symlinked root ({lane}) listed nothing and said nothing on the {engine} "
            f"lane: total_count={r.total_count} files={r.files!r}")

    def test_plain_and_empty_roots_keep_their_answer(self, linked, monkeypatch):
        """Following the operand must not invent matches or move an ordinary root."""
        from tools.file_tools import _get_file_ops

        ops = _get_file_ops(task_id="t-symlink-files-guards")
        self._pin_engine(monkeypatch, ops, "find")
        plain = ops.search("*.md", path=str(linked / "target"), target="files")
        assert plain.error is None, plain.error
        assert plain.total_count >= 1 and any(f.endswith("real.md") for f in plain.files)
        for root in (str(linked / "empty"), str(linked / "emptylink")):
            nothing = ops.search("*.md", path=root, target="files")
            assert nothing.error is None and nothing.total_count == 0, (
                f"an empty root ({root}) answered {nothing.total_count} file(s): {nothing.files!r}")

    def test_symlinked_content_root_under_a_dot_dir_matches_on_the_grep_lane(self, tmp_path, monkeypatch):
        """The pruned grep lane (root under a dot-dir) must search through a symlinked
        root instead of answering a silent zero (#116270).

        ``find <link> -type f`` returned no files on every platform, so the pipeline was
        byte-identical to "no match"; ``find -H`` follows the operand.
        """
        from tools.file_tools import _get_file_ops

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
        hidden = tmp_path / ".dot"
        (hidden / "real").mkdir(parents=True)
        (hidden / "real" / "f.md").write_text("NEEDLE\n")
        (hidden / "link.md").symlink_to(hidden / "real" / "f.md")
        (hidden / "dirlink").symlink_to(hidden / "real")

        ops = _get_file_ops(task_id="t-symlink-content-grep")
        if not ops._has_command("grep"):
            pytest.skip("grep not installed")
        self._pin_engine(monkeypatch, ops, "grep")
        for root in ("link.md", "dirlink"):
            r = ops.search("NEEDLE", path=str(hidden / root), target="content")
            assert r.error is None, r.error
            assert r.total_count == 1, (
                f"symlinked root {root} answered total_count={r.total_count} on the grep lane")
        miss = ops.search("ABSENT_TOKEN", path=str(hidden / "dirlink"), target="content")
        assert miss.error is None and miss.total_count == 0

    def test_a_symlinked_root_pointing_at_home_is_still_refused(self, tmp_path, monkeypatch):
        """The no-rg breadth guard must classify the link's target (#116270)."""
        import tools.file_operations as file_operations
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        home = tmp_path / "home"
        home.mkdir()
        (tmp_path / "link-to-home").symlink_to(home)
        monkeypatch.setattr(file_operations, "_HOME", str(home))
        ops = ShellFileOperations(LocalEnvironment(str(tmp_path)))

        assert ops._is_broad_local_search_root(str(tmp_path / "link-to-home")) is True
