"""gh-shim detection and the callers that must not run `gh auth token` through it."""

from unittest.mock import patch


class TestGhShimSkip:
    """A gh-shim refuses `gh auth token` (I4): never probe through it.

    Regression: every agent start ran `gh auth token` via the shim and the
    intercept wrapper, logging 2-3 REFUSE lines each (194 in shim.log).
    """

    _MARKERS = ("HERMES_AGENT", "AI_AGENT", "HERMES_PROFILE", "HERMES_GH_LANE", "GH_SHIM_LANE", "GH_SHIM_REAL")

    def _env(self, **kw):
        return {"PATH": "/usr/bin", **kw}

    def _script(self, path, body):
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def test_binary_in_gh_shim_dir_is_fronted(self, tmp_path):
        from hermes_cli.gh_shim import gh_is_shim_fronted
        d = tmp_path / "var" / "gh-shim"
        d.mkdir(parents=True)
        gh = self._script(d / "gh", 'exec python3 gh-shim.py "$@"\n')
        assert gh_is_shim_fronted(gh, self._env()) is True
        assert gh_is_shim_fronted(gh, self._env(GH_SHIM_REAL="1")) is False

    def test_intercept_wrapper_fronted_only_with_agent_marker(self, tmp_path):
        from hermes_cli.gh_shim import gh_is_shim_fronted
        gh = self._script(tmp_path / "gh", 'shim="$HOME/.hermes/var/gh-shim/gh"\nexec "$shim" "$@"\n')
        assert gh_is_shim_fronted(gh, self._env()) is False
        assert gh_is_shim_fronted(gh, self._env(HERMES_AGENT="0")) is False
        assert gh_is_shim_fronted(gh, self._env(HERMES_AGENT="1")) is True
        for marker in ("AI_AGENT", "HERMES_PROFILE", "HERMES_GH_LANE", "GH_SHIM_LANE"):
            assert gh_is_shim_fronted(gh, self._env(**{marker: "x"})) is True, marker
        assert gh_is_shim_fronted(gh, self._env(HERMES_PROFILE="x", GH_SHIM_REAL="1")) is False

    def test_plain_gh_is_not_fronted(self, tmp_path):
        from hermes_cli.gh_shim import gh_is_shim_fronted
        gh = self._script(tmp_path / "gh", 'exec /usr/bin/true "$@"\n')
        binary = tmp_path / "gh-bin"
        binary.write_bytes(b"\x7fELF gh-shim")
        env = self._env(HERMES_PROFILE="x")
        assert gh_is_shim_fronted(gh, env) is False
        assert gh_is_shim_fronted(str(binary), env) is False
        assert gh_is_shim_fronted(None, env) is False
        assert gh_is_shim_fronted(str(tmp_path / "missing"), env) is False

    def test_git_credentials_skip_a_shim_and_run_a_real_gh(self, tmp_path, monkeypatch):
        from hermes_cli import git_credentials
        for k in self._MARKERS:
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("HERMES_PROFILE", "worker")
        d = tmp_path / "gh-shim"
        d.mkdir()
        shim = self._script(d / "gh", "exit 3\n")
        wrapper = self._script(tmp_path / "wrapped-gh", 'exec "$HOME/.hermes/var/gh-shim/gh" "$@"\n')
        real = self._script(tmp_path / "real-gh", "echo gho_real\n")
        ran = []

        class R:
            returncode, stdout = 0, "gho_real\n"

        def fake_run(cmd, **kw):
            ran.append(cmd[0])
            return R()

        monkeypatch.setattr(git_credentials.subprocess, "run", fake_run)
        for fronted in (shim, wrapper):
            monkeypatch.setattr(git_credentials.shutil, "which", lambda name, path=fronted: path)
            assert git_credentials._gh_cli_token() is None
        assert ran == []
        monkeypatch.setattr(git_credentials.shutil, "which", lambda name: real)
        assert git_credentials._gh_cli_token() == "gho_real"
        assert ran == [real]

    def test_pr_preview_skips_a_shim_and_runs_a_real_gh(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        from hermes_cli import github_pr_preview as preview
        for k in self._MARKERS:
            monkeypatch.delenv(k, raising=False)
        d = tmp_path / "gh-shim"
        d.mkdir()
        shim = self._script(d / "gh", "exit 3\n")
        real = self._script(tmp_path / "real-gh", "echo gho_real\n")
        ran = []

        def fake_probe(cmd, **kw):
            ran.append(cmd[0])
            return SimpleNamespace(returncode=0, stdout="gho_real\n")

        monkeypatch.setattr(preview, "bounded_probe_run", fake_probe)
        monkeypatch.setattr(preview, "_gh_path", lambda: shim)
        assert preview._read_gh_token() is None
        assert ran == []
        monkeypatch.setattr(preview, "_gh_path", lambda: real)
        assert preview._read_gh_token() == "gho_real"
        assert ran == [real]

    def test_skills_hub_skips_gh_cli_under_shim(self, tmp_path, monkeypatch):
        from tools import skills_hub_github as skills_hub  # GitHubAuth's home after upstream's hub split
        from hermes_cli import git_credentials
        d = tmp_path / "gh-shim"
        d.mkdir()
        shim = self._script(d / "gh", "exit 3\n")
        monkeypatch.delenv("GH_SHIM_REAL", raising=False)
        monkeypatch.setattr(skills_hub.shutil, "which", lambda name: shim)
        with patch.object(git_credentials.subprocess, "run") as run:
            assert skills_hub.GitHubAuth()._try_gh_cli() is None
        run.assert_not_called()

    def test_update_check_skips_gh_cli_under_shim(self, tmp_path, monkeypatch):
        """hermes_cli.github_api (upstream's update-check client): a shimmed gh means anonymous, a real one its token."""
        from hermes_cli import github_api
        for k in (*self._MARKERS, *github_api.GITHUB_TOKEN_ENV_VARS):
            monkeypatch.delenv(k, raising=False)
        d = tmp_path / "gh-shim"
        d.mkdir()
        shim, real = self._script(d / "gh", "exit 3\n"), self._script(tmp_path / "gh", "echo gho_real\n")

        def lookup(gh):
            monkeypatch.setattr(github_api, "_gh_cli_probed", False)
            monkeypatch.setattr(github_api, "_gh_cli_cache", None)
            monkeypatch.setattr(github_api.shutil, "which", lambda name: gh)
            with patch.object(github_api.subprocess, "run") as run:
                run.return_value.returncode, run.return_value.stdout = 0, "gho_real\n"
                return github_api.github_token(), run.call_count

        assert lookup(shim) == (None, 0)
        assert lookup(real) == ("gho_real", 1)
