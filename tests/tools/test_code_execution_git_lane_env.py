"""execute_code keeps the gh/git LANE env (t_45c11886).

Before: the scrub dropped GIT_CONFIG_KEY_* (KEY substring), GIT_AUTHOR_* (AUTH
substring) and the agent marker, so sandbox git fell back to the global
``gh auth git-credential`` helper and the gh shim could not resolve a profile.
"""

import subprocess

import pytest

from tools.code_execution_env import _scrub_child_env  # moved out of code_execution_tool upstream

SHIM = "/home/u/.h/var/gh-shim/gh"


def _scrub(env):
    return _scrub_child_env(env, is_passthrough=lambda _n: False, is_windows=False)


def _lane_env():
    return {
        "PATH": "/home/u/.h/var/gh-shim:/usr/bin",
        "HERMES_HOME": "/home/u/.h/profiles/daedalus",
        "HERMES_AGENT": "true",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": f"!{SHIM} auth git-credential",
        "GIT_AUTHOR_NAME": "ang-fleet-workers[bot]",
        "GIT_AUTHOR_EMAIL": "1+ang-fleet-workers[bot]@users.noreply.github.com",
        "GIT_COMMITTER_NAME": "ang-fleet-workers[bot]",
        "GIT_COMMITTER_EMAIL": "1+ang-fleet-workers[bot]@users.noreply.github.com",
    }


def test_lane_env_survives_scrub():
    env = _lane_env()
    out = _scrub(env)
    for k, v in env.items():
        assert out.get(k) == v, k


def test_non_helper_git_config_group_is_dropped_whole():
    env = _lane_env()
    env["GIT_CONFIG_COUNT"] = "3"
    env["GIT_CONFIG_KEY_2"] = "http.https://github.com/.extraheader"
    env["GIT_CONFIG_VALUE_2"] = "AUTHORIZATION: bearer sekrit"
    out = _scrub(env)
    assert not [k for k in out if k.startswith("GIT_CONFIG_")]
    assert "sekrit" not in repr(out)


def test_count_mismatch_or_garbage_drops_group():
    env = _lane_env()
    env["GIT_CONFIG_COUNT"] = "3"  # KEY_2 missing
    assert not [k for k in _scrub(env) if k.startswith("GIT_CONFIG_")]
    env["GIT_CONFIG_COUNT"] = "nope"
    assert not [k for k in _scrub(env) if k.startswith("GIT_CONFIG_")]


def test_secret_git_vars_still_blocked():
    out = _scrub({"GIT_ASKPASS_TOKEN": "x", "GH_TOKEN": "y", "GITHUB_TOKEN": "z"})
    assert out == {} or not {"GIT_ASKPASS_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"} & set(out)


# -- C3 #1254 ------------------------------------------------------------------------------
def test_helper_value_with_inline_secret_drops_group():
    for bad in ("!f() { echo password=hunter2; }; f", "!/usr/bin/helper ghp_abc123DEF456",
                "store --file=/tmp/creds"):
        env = _lane_env()
        env["GIT_CONFIG_VALUE_1"] = bad
        out = _scrub(env)
        assert not [k for k in out if k.startswith("GIT_CONFIG_")], bad


def test_secondary_profile_gets_its_own_home_and_no_launch_lane(monkeypatch):
    import hermes_constants

    active = "/home/u/.h/profiles/argus"
    monkeypatch.setattr(hermes_constants, "get_hermes_home_override", lambda: active)
    out = _scrub(_lane_env())
    assert out["HERMES_HOME"] == active
    assert not [k for k in out if k.startswith(("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_"))]


def test_launch_profile_override_keeps_lane(monkeypatch):
    import hermes_constants

    env = _lane_env()
    monkeypatch.setattr(hermes_constants, "get_hermes_home_override", lambda: env["HERMES_HOME"])
    out = _scrub(env)
    for k, v in env.items():
        assert out.get(k) == v, k


# -- t_8731edb8: a pool host's list also carries useHttpPath, insteadOf and core.hooksPath -------
def _pool_env():
    env = _lane_env()
    env.update({
        "GIT_CONFIG_COUNT": "5",
        "GIT_CONFIG_VALUE_1": "!/home/u/.hermes-worker/bin/fleet-gh-cred.py git-credential",
        "GIT_CONFIG_KEY_2": "credential.https://github.com.useHttpPath", "GIT_CONFIG_VALUE_2": "true",
        "GIT_CONFIG_KEY_3": "url.https://github.com/.insteadOf", "GIT_CONFIG_VALUE_3": "git@github.com:",
        "GIT_CONFIG_KEY_4": "core.hooksPath", "GIT_CONFIG_VALUE_4": "/home/u/.hermes-worker/git-hooks",
    })
    return env


@pytest.mark.platforms("posix")
def test_pool_host_git_gets_its_login_in_the_child(tmp_path):
    """Real git, run with the scrubbed env, asks the exported helper and is answered."""
    helper = tmp_path / "cred"
    helper.write_text("#!/bin/sh\necho username=lane-bot\necho password=stub\n")
    helper.chmod(0o755)
    env = _pool_env() | {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                         "GIT_CONFIG_VALUE_1": f"!{helper} git-credential"}
    done = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\npath=o/r.git\n\n",
                          env=_scrub(env) | {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"},
                          cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False)
    assert "username=lane-bot" in done.stdout, done.stderr
    assert "path=o/r.git" in done.stdout  # useHttpPath reached git too


def test_pool_host_list_survives_scrub_and_the_switch_turns_it_off(monkeypatch):
    env = _pool_env()
    out = _scrub(env)
    assert {k: out.get(k) for k in env} == env

    monkeypatch.setattr("tools.code_execution_tool._load_config", lambda: {"git_lane_settings": False})
    assert not [k for k in _scrub(env) if k.startswith("GIT_CONFIG_")]
    assert _scrub(_lane_env())["GIT_CONFIG_COUNT"] == "2"  # helpers alone still pass


@pytest.mark.parametrize(("key", "value"), [
    ("url.https://x-access-token:sekrit@github.com/.insteadOf", "git@github.com:"),
    ("url.https://github.com/.insteadOf", "https://u:sekrit@github.com/"),
    ("core.hooksPath", "/hooks; echo sekrit"),
    ("credential.https://github.com.useHttpPath", "sekrit"),
    ("credential.https://github.com.username", "sekrit"),
])
def test_a_setting_that_could_hold_a_secret_drops_the_list(key, value):
    env = _pool_env() | {"GIT_CONFIG_KEY_3": key, "GIT_CONFIG_VALUE_3": value}
    out = _scrub(env)
    assert not [k for k in out if k.startswith("GIT_CONFIG_")]
    assert "sekrit" not in repr(out)
