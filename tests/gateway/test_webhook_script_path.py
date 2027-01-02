"""Route scripts must live under the home's scripts dir, also while a deploy moves the link behind it."""
from pathlib import Path

import pytest

from gateway.platforms.webhook_filters import _resolve_script_path


@pytest.fixture
def home(tmp_path, monkeypatch):
    """``scripts`` is a link into a release, as on a deployed home."""
    home = tmp_path / "home"
    for release in ("old", "new"):
        scripts = home / "releases" / release / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "job.py").write_text("")
        (scripts / "sneaky.py").symlink_to(home / "evil.py")
        (scripts.parent / "evil.py").write_text("")
    (home / "evil.py").write_text("")
    (home / "releases" / "current").symlink_to("old")
    (home / "scripts").symlink_to("releases/current/scripts")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.fixture
def deploy_after(home, monkeypatch):
    """``deploy_after(n)`` moves ``current`` right after the n-th later resolve() that goes through it."""
    current = home / "releases" / "current"
    real_resolve = Path.resolve

    def point_at(release):
        current.unlink()
        current.symlink_to(release)

    def arm(nth):
        point_at("old")
        reads = []

        def resolve(self, strict=False):
            out = real_resolve(self, strict=strict)
            if "releases" in out.parts and "releases" not in self.parts:
                reads.append(self)
                if len(reads) == nth:
                    point_at("new")
            return out

        monkeypatch.setattr(Path, "resolve", resolve)
        return lambda: len(reads) >= nth

    return arm


@pytest.mark.parametrize("script", ["job.py", "{home}/scripts/job.py", "~/.hermes/scripts/job.py"])
def test_deploy_between_the_reads_does_not_refuse_a_good_script(home, deploy_after, script):
    """``releases/current`` moved between two reads of scripts/, and a good script was refused."""
    moves = 0
    for nth in (1, 2, 3):  # wherever the move lands
        moved = deploy_after(nth)
        path, error = _resolve_script_path(script.format(home=home))
        assert error is None, (nth, error)
        assert path.name == "job.py"
        moves += moved()
    assert moves


def _assert_refused(deploy_after, script):
    for nth in (1, 2, 3):
        deploy_after(nth)
        path, error = _resolve_script_path(script)
        assert path is None and "resolves outside" in error, (script, nth, error)


@pytest.mark.parametrize("script", [
    "../evil.py", "../../../evil.py", "{home}/scripts/../evil.py", "~/.hermes/scripts/../evil.py",
])
def test_dotdot_out_of_the_scripts_dir_is_refused(home, deploy_after, script):
    _assert_refused(deploy_after, script.format(home=home))


@pytest.mark.parametrize("script", ["{home}/evil.py", "~/.hermes/evil.py", "~/.hermes"])
def test_absolute_path_outside_the_scripts_dir_is_refused(home, deploy_after, script):
    _assert_refused(deploy_after, script.format(home=home))


@pytest.mark.parametrize("script", ["sneaky.py", "{home}/scripts/sneaky.py", "~/.hermes/scripts/sneaky.py"])
def test_symlink_out_of_the_scripts_dir_is_refused(home, deploy_after, script):
    _assert_refused(deploy_after, script.format(home=home))
