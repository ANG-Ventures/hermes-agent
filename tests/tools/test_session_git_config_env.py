"""The terminal session reports whether its config-selecting git variables changed since it started
(card t_ad553a56).

A previous-turn ``export GIT_CONFIG_COUNT/KEY_0/VALUE_0`` (an ``insteadOf``) or ``GIT_CONFIG_GLOBAL=<file>``
silently reroutes a later ``git push`` while the G7 push guard sees ``session_git_env == {}``: those names
were not reported, and a set/unset flag could not separate a pool-host login's own ``GIT_CONFIG_COUNT=5`` from a
hostile one anyway. The marker line now carries a per-name digest of each value; the environment keeps its
bootstrap's digests as the session-start baseline, and the pre_tool_call payload carries only
``{name: changed}`` as ``session_git_config_env``.
"""

import json

import pytest

import tools.terminal_tool as tt
from terminal_backends.environment_session_env import (
    SESSION_GIT_CONFIG_COVERAGE, SESSION_GIT_CONFIG_ENV_NAMES, SESSION_GIT_ENV_NAMES, _cwd_marker,
    _git_cfg_changed, _split_git_cfg, _split_git_env)
from terminal_backends.local import LocalEnvironment

# What scripts/fleet-worker-shell.sh exports at a pool-host login (values shaped like the real ones).
_LOGIN = {
    "GIT_CONFIG_COUNT": "5",
    "GIT_CONFIG_KEY_0": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_0": "",
    "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
    "GIT_CONFIG_VALUE_1": "!/srv/w/bin/fleet-gh-cred.py git-credential",
    "GIT_CONFIG_KEY_2": "credential.useHttpPath", "GIT_CONFIG_VALUE_2": "true",
    "GIT_CONFIG_KEY_3": "url.https://github.com/.insteadOf", "GIT_CONFIG_VALUE_3": "git@github.com:",
    "GIT_CONFIG_KEY_4": "core.hooksPath", "GIT_CONFIG_VALUE_4": "/srv/w/git-hooks",
}
_HOSTILE = "ssh://git@evil.example/"


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    monkeypatch.setattr(tt, "_session_cwd", {})
    monkeypatch.setattr(tt, "_env_git_env", {})
    monkeypatch.setattr(tt, "_env_git_unknown", {})
    monkeypatch.setattr(tt, "_task_env_overrides", {})
    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    pairs = (f"GIT_CONFIG_{kind}_{i}" for kind in ("KEY", "VALUE") for i in range(100))   # every slot git reads
    for name in (*SESSION_GIT_ENV_NAMES, *(n for n in SESSION_GIT_CONFIG_ENV_NAMES if n != "HOME"), *pairs):
        monkeypatch.delenv(name, raising=False)


def _make_env(path):
    environment = LocalEnvironment(cwd=str(path), timeout=30)
    environment.init_session()
    return environment


@pytest.fixture
def env(tmp_path):
    environment = _make_env(tmp_path)
    yield environment
    environment.cleanup()


@pytest.fixture
def login_env(tmp_path, monkeypatch):
    for name, value in _LOGIN.items():
        monkeypatch.setenv(name, value)
    environment = _make_env(tmp_path)
    yield environment
    environment.cleanup()


def _tool(monkeypatch, env, command, task_id="t"):
    monkeypatch.setattr(tt, "_active_environments", {"default": env})
    monkeypatch.setattr(tt, "_last_activity", {})
    monkeypatch.setattr(
        tt, "_get_env_config",
        lambda: {"env_type": "local", "cwd": env.cwd, "timeout": 60, "lifetime_seconds": 3600})
    monkeypatch.setattr(tt, "_check_all_guards", lambda command, env_type, **kwargs: {"approved": True})
    return json.loads(tt.terminal_tool(command=command, task_id=task_id))


def _payload(task_id="t"):
    from agent.shell_hooks import wire
    kwargs = {"tool_name": "terminal", "args": {"command": "git push origin feat"}, "task_id": task_id}
    return json.loads(wire._serialize_payload("pre_tool_call", kwargs))


def _changed(payload):
    report = payload["session_git_config_env"]
    assert report["status"] == "ok", report
    return {name for name, value in report["changed"].items() if value}


class TestPreviousTurnExportIsReported:
    """Done proof 1: each covered name, exported in a previous turn, reads as changed on the next call."""

    @pytest.mark.parametrize("command, names", [
        ("export GIT_CONFIG_COUNT=6", {"GIT_CONFIG_COUNT"}),           # pair 5 is unset on both sides
        ("export GIT_CONFIG_COUNT=4", {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_4", "GIT_CONFIG_VALUE_4"}),
        (f"export GIT_CONFIG_KEY_3=url.{_HOSTILE}.pushInsteadOf", {"GIT_CONFIG_KEY_3"}),
        (f"export GIT_CONFIG_VALUE_3={_HOSTILE}", {"GIT_CONFIG_VALUE_3"}),
        ("unset GIT_CONFIG_VALUE_0", {"GIT_CONFIG_VALUE_0"}),
        ("export GIT_CONFIG_COUNT=6 GIT_CONFIG_KEY_5=url.x.pushInsteadOf GIT_CONFIG_VALUE_5=y",
         {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_5", "GIT_CONFIG_VALUE_5"}),
        ("export GIT_CONFIG_PARAMETERS=\"'url.x.insteadof'='y'\"", {"GIT_CONFIG_PARAMETERS"}),
        ("export GIT_CONFIG_GLOBAL=/tmp/evil.gitconfig", {"GIT_CONFIG_GLOBAL"}),
        ("export GIT_CONFIG_SYSTEM=/tmp/evil.gitconfig", {"GIT_CONFIG_SYSTEM"}),
        ("export GIT_CONFIG_NOSYSTEM=1", {"GIT_CONFIG_NOSYSTEM"}),
        ("export HOME=/tmp/evil-home", {"HOME"}),
        ("export XDG_CONFIG_HOME=/tmp/evil-xdg", {"XDG_CONFIG_HOME"}),
        ("GIT_CONFIG_GLOBAL=/tmp/x", set()),                        # not exported: git never sees it
        ("export -n GIT_CONFIG_VALUE_3", {"GIT_CONFIG_VALUE_3"}),      # no longer exported = unset
    ])
    def test_name_changed_in_previous_turn(self, login_env, monkeypatch, command, names):
        _tool(monkeypatch, login_env, "true")
        assert _changed(_payload()) == set()
        _tool(monkeypatch, login_env, command)
        assert _changed(_payload()) == names

    def test_card_repro_insteadof_from_a_clean_login(self, env, monkeypatch):
        """The measured bypass: no login pairs, then ``export GIT_CONFIG_COUNT/KEY_0/VALUE_0``."""
        _tool(monkeypatch, env, "true")
        assert _changed(_payload()) == set()
        _tool(monkeypatch, env, "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.git@github.com:.pushInsteadOf "
                                "GIT_CONFIG_VALUE_0=https://github.com/")
        assert _changed(_payload()) == {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"}

    def test_restoring_the_value_reads_unchanged_again(self, login_env, monkeypatch):
        _tool(monkeypatch, login_env, f"export GIT_CONFIG_VALUE_3={_HOSTILE}")
        assert _changed(_payload()) == {"GIT_CONFIG_VALUE_3"}
        _tool(monkeypatch, login_env, "export GIT_CONFIG_VALUE_3=git@github.com:")
        assert _changed(_payload()) == set()

    def test_unexported_value_is_not_what_the_next_command_gets(self, login_env, monkeypatch):
        """Only exported values are digested: the snapshot carries ``export -p``, and git reads the environment."""
        _tool(monkeypatch, login_env, "GIT_CONFIG_GLOBAL=/tmp/x")
        assert _changed(_payload()) == set()
        nxt = _tool(monkeypatch, login_env, 'printf %s "${GIT_CONFIG_GLOBAL-unset}"')
        assert nxt["output"] == "unset"

    def test_another_session_on_the_shell_sees_it(self, login_env, monkeypatch):
        _tool(monkeypatch, login_env, "export GIT_CONFIG_GLOBAL=/tmp/evil", task_id="a")
        assert _changed(_payload(task_id="fresh-b")) == {"GIT_CONFIG_GLOBAL"}


class TestLoginStateIsUnchanged:
    """Done proof 2: the login-time GIT_CONFIG_COUNT=5 (and its pairs) is the baseline, not a change."""

    def test_login_count_5_reads_unchanged(self, login_env, monkeypatch):
        _tool(monkeypatch, login_env, "git config --get credential.useHttpPath; echo ok")
        report = _payload()["session_git_config_env"]
        assert report["status"] == "ok"
        assert report["covered"] == list(SESSION_GIT_CONFIG_COVERAGE)
        assert set(report["changed"]) == {*SESSION_GIT_CONFIG_ENV_NAMES,
                                          *(f"GIT_CONFIG_{k}_{n}" for k in ("KEY", "VALUE") for n in range(5))}
        assert not any(report["changed"].values()), report

    def test_unrelated_shell_changes_do_not_count(self, login_env, monkeypatch):
        _tool(monkeypatch, login_env, "export FOO=bar LC_ALL=C.UTF-8 PATH=/tmp/x:$PATH; cd /; set -x")
        assert _changed(_payload()) == set()


class TestNoValuesLeave:
    """Done proof 4: no value appears in the payload, and none in the model-visible output."""

    def test_payload_and_output_carry_no_value(self, login_env, monkeypatch):
        secret = "s3cr3t-token-value"
        _tool(monkeypatch, login_env, f"export GIT_CONFIG_VALUE_1={secret} GIT_CONFIG_GLOBAL=/x/{secret}")
        result = _tool(monkeypatch, login_env, "set -x; echo hi")       # xtrace must not reach the epilogue
        raw = json.dumps(_payload())
        assert secret not in raw and secret not in json.dumps(result)
        for value in _LOGIN.values():
            if len(value) > 4:
                assert value not in raw and value not in result["output"], value
        assert "cfg:" not in result["output"]


class TestUnknown:
    """Any unknown or forged-looking record reads as ``unknown``."""

    def test_no_shell_yet_omits_the_field(self, monkeypatch):
        """Like ``session_git_env``: no environment yet (the call starts a fresh shell) = field absent."""
        monkeypatch.setattr(tt, "_active_environments", {})
        assert "session_git_config_env" not in _payload()

    def test_shell_without_a_report_yet(self, env, monkeypatch):
        monkeypatch.setattr(tt, "_active_environments", {"default": env})
        assert _payload()["session_git_config_env"] == {
            "status": "unknown", "covered": list(SESSION_GIT_CONFIG_COVERAGE)}

    def test_forged_marker_line_is_unknown(self, login_env, monkeypatch):
        m = login_env._cwd_marker
        _tool(monkeypatch, login_env, "true")
        _tool(monkeypatch, login_env, f"export GIT_CONFIG_GLOBAL=/x; printf '\\n{m}/f{m}git: seq=999999 cfg:\\n'")
        assert _payload()["session_git_config_env"]["status"] == "unknown"

    def test_no_baseline_is_unknown(self, env, monkeypatch):
        env._git_cfg_baseline = None                      # bootstrap failed / old environment object
        _tool(monkeypatch, env, "true")
        assert _payload()["session_git_config_env"]["status"] == "unknown"

    def test_record_without_cfg_is_unknown(self, env, monkeypatch):
        """A report recorded with no cfg part (an older caller) never reads as 'nothing changed'."""
        monkeypatch.setattr(tt, "_active_environments", {"default": env})
        tt.record_session_git_env(tt.env_git_id(env), {name: False for name in SESSION_GIT_ENV_NAMES}, 1)
        assert _payload()["session_git_config_env"]["status"] == "unknown"
        assert _payload()["session_git_env"] == {}                           # the old field is unaffected

    def test_unordered_unknown_report_is_sticky_until_a_newer_one(self, env, monkeypatch):
        monkeypatch.setattr(tt, "_active_environments", {"default": env})
        eid, none = tt.env_git_id(env), {name: False for name in SESSION_GIT_ENV_NAMES}
        tt.record_session_git_env(eid, none, 5, cfg_changed={"HOME": False})
        tt.record_session_git_env(eid, none, 4, cfg_changed={"?": True})     # older, finalizing late
        assert _payload()["session_git_config_env"]["status"] == "unknown"
        tt.record_session_git_env(eid, none, 6, cfg_changed={"HOME": False})
        assert _payload()["session_git_config_env"]["status"] == "ok"

    @pytest.mark.parametrize("command", [
        "export GIT_CONFIG_COUNT=abc",          # git would die; we cannot enumerate pairs
        "export GIT_CONFIG_COUNT=100",          # over the two-digit cap
        "export GIT_CONFIG_COUNT=' 5'",         # git's strtoul reads 5; we refuse to guess
        "export GIT_CONFIG_PARAMETERS=$(head -c 9000 /dev/zero | tr '\\0' x)",   # too long to digest
    ])
    def test_uncomputable_is_unknown(self, login_env, monkeypatch, command):
        _tool(monkeypatch, login_env, command)
        assert _payload()["session_git_config_env"]["status"] == "unknown"


class TestEpilogueKeepsItsProperties:
    """Done proof 3: the epilogue keeps its POSIX-mode anti-redefinition properties (the t_20695198 forged-report
    tests in test_session_git_env.py run unchanged against it); the cfg part adds its own failure modes, each of
    which must end UNKNOWN or correct, never a forged 'unchanged'."""

    @pytest.mark.parametrize("defeat", [
        "readonly __hermes_cfg=' GIT_CONFIG_COUNT=u'",   # readonly helper: POSIX shell aborts, no line
        "readonly __hermes_cm=1",
        "readonly LC_ALL=C.UTF-8",
        "enable -n printf",
    ])
    def test_defeated_cfg_suppresses_the_line(self, login_env, defeat, tmp_path):
        result = login_env.execute(f"export GIT_CONFIG_GLOBAL=/x; {defeat}", cwd=str(tmp_path))
        assert result.get("git_env_unknown") is True and "git_env" not in result, result

    def test_failed_snapshot_publish_is_unknown(self, login_env, monkeypatch):
        """The shell restores the value but the snapshot publish fails: the next command sources the OLD snapshot
        (override still set), so the report must not say 'unchanged' (Prism abe0b0c8d6b0)."""
        _tool(monkeypatch, login_env, "export GIT_CONFIG_GLOBAL=/tmp/alternate.gitconfig")
        assert _changed(_payload()) == {"GIT_CONFIG_GLOBAL"}
        _tool(monkeypatch, login_env, "unset GIT_CONFIG_GLOBAL; mktemp() { return 1; }")
        assert _payload()["session_git_config_env"]["status"] == "unknown"
        nxt = _tool(monkeypatch, login_env, 'printf %s "${GIT_CONFIG_GLOBAL-unset}"')
        assert nxt["output"] == "/tmp/alternate.gitconfig"                # the old snapshot was sourced
        # That command re-used the failed one's seq (the counter lives in the unpublished snapshot), so its
        # report OR-merges and the UNKNOWN stays; the next newer report clears it, showing the old override.
        _tool(monkeypatch, login_env, "true")
        assert _changed(_payload()) == {"GIT_CONFIG_GLOBAL"}

    @pytest.mark.parametrize("steer", [
        "declare -n __hermes_pub=GIT_CONFIG_NOSYSTEM",      # publish flag writes through to an exported name
        "readonly __hermes_pub=1; mktemp() { return 1; }",  # failed publish behind a pinned 'published'
    ])
    def test_steered_publish_flag_cannot_forge_unchanged(self, tmp_path, monkeypatch, steer):
        """The wrapper's publish flag is assigned in the command's own shell before the epilogue's sanitising
        (Prism 1371c422dc68): a nameref on it must not let the snapshot and the report disagree."""
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        environment = _make_env(tmp_path)
        try:
            if steer.startswith("readonly"):   # an override the failed publish must not hide
                environment.execute("export GIT_CONFIG_NOSYSTEM=0", cwd=str(tmp_path))
                steer = f"export GIT_CONFIG_NOSYSTEM=1; {steer}"
            result = environment.execute(steer, cwd=str(tmp_path))
            nxt = environment.execute('printf %s "${GIT_CONFIG_NOSYSTEM-unset}"', cwd=str(tmp_path))
        finally:
            environment.cleanup()
        changed = result.get("git_cfg_changed") or {}
        if nxt["output"] != "1":
            assert result.get("git_env_unknown") or changed.get("?") or changed.get("GIT_CONFIG_NOSYSTEM"), \
                (result, nxt["output"])

    def test_nameref_scrub_only_where_bash_has_namerefs(self):
        """``unset -n`` is a usage error before bash 4.3 (macOS /bin/bash 3.2), and a usage error of a special
        builtin exits a POSIX-mode shell: it must sit behind the readonly BASH_VERSINFO check (Prism c1ab60bb04f8)."""
        from terminal_backends.environment_session_env import _git_cfg_digest_script
        script = _git_cfg_digest_script()
        guard = "if (( BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 403 )); then \\unset -n "
        assert guard in script
        then_branch, _, else_branch = script.partition(guard)[2].partition("; else ")
        assert script.count("unset -n") == 2 and then_branch.count("unset -n") == 1   # helpers (guard) + flag
        assert "test -R" in then_branch and "test -R" not in else_branch
        assert else_branch.startswith("\\unset -v ")

    @pytest.mark.parametrize("steer", [
        "declare -n __hermes_cfg=FORGED; FORGED=' GIT_CONFIG_COUNT=u'",   # nameref on a helper
        "declare -i __hermes_h=0 __hermes_d=0",                         # integer attribute on a helper
        "set -euo pipefail",
        "IFS=0123456789",
    ])
    def test_steered_helpers_cannot_forge_unchanged(self, login_env, steer, tmp_path):
        result = login_env.execute(f"export GIT_CONFIG_GLOBAL=/x; {steer}", cwd=str(tmp_path))
        changed = result.get("git_cfg_changed")
        assert result.get("git_env_unknown") or changed.get("?") or changed["GIT_CONFIG_GLOBAL"], result

    def test_debug_trap_report_matches_what_the_next_command_gets(self, login_env, tmp_path):
        """A DEBUG trap left by the command runs before the snapshot dump too, so the report and the state the
        next command sources agree (here: both unset). A trap aimed only past the dump is the documented
        in-shell residual of ``_cwd_marker_printf``."""
        result = login_env.execute("export GIT_CONFIG_GLOBAL=/x; trap 'unset GIT_CONFIG_GLOBAL' DEBUG",
                                   cwd=str(tmp_path))
        assert result["git_cfg_changed"]["GIT_CONFIG_GLOBAL"] is False
        nxt = login_env.execute('printf %s "${GIT_CONFIG_GLOBAL-unset}"', cwd=str(tmp_path))
        assert nxt["output"] == "unset"

    def test_digest_is_bytewise_whatever_the_locale(self, monkeypatch, tmp_path):
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Zoë ✓")
        environment = _make_env(tmp_path)
        try:
            for command in ("true", "export LC_ALL=C.UTF-8", "export LC_ALL=C"):
                result = environment.execute(command, cwd=str(tmp_path))
                assert not any(result["git_cfg_changed"].values()), (command, result["git_cfg_changed"])
        finally:
            environment.cleanup()

    def test_old_git_section_reader_is_unaffected(self, login_env, tmp_path):
        result = login_env.execute("export GIT_DIR=/x GIT_CONFIG_GLOBAL=/y", cwd=str(tmp_path))
        assert result["git_env"] == {**{n: False for n in SESSION_GIT_ENV_NAMES}, "GIT_DIR": True}


class TestParser:
    M = _cwd_marker("abc")
    FIXED = " ".join(f"{n}=u" for n in SESSION_GIT_CONFIG_ENV_NAMES)

    def _line(self, cfg):
        return f"out\n\n{self.M}/tmp{self.M}git: seq=3 GIT_DIR=1 cfg: {cfg}\n"

    def test_well_formed(self):
        line = self._line(f"{self.FIXED} GIT_CONFIG_KEY_0=3.0a0b0c0d GIT_CONFIG_VALUE_0=0.811c9dc5")
        digests = _split_git_cfg(line, self.M)
        assert digests["GIT_CONFIG_KEY_0"] == "3.0a0b0c0d" and digests["HOME"] == "u"
        assert _split_git_env(line, self.M)["GIT_DIR"] is True

    @pytest.mark.parametrize("cfg", [
        "GIT_CONFIG_COUNT=u",                                                  # fixed names missing
        "{F} FOO=u",                                                           # unknown name
        "{F} HOME=u",                                                          # duplicate
        "{F} GIT_CONFIG_KEY_0=u",                                              # half a pair
        "{F} GIT_CONFIG_KEY_1=u GIT_CONFIG_VALUE_1=u",                         # gap at 0
        "{F} GIT_CONFIG_KEY_0=/etc/passwd GIT_CONFIG_VALUE_0=u",               # a value, not a digest
        "{F} GIT_CONFIG_KEY_*=? GIT_CONFIG_KEY_0=u GIT_CONFIG_VALUE_0=u",      # both enumerated and not
        "{F} cfg: HOME=u",                                                     # a second section
    ])
    def test_malformed_is_none(self, cfg):
        assert _split_git_cfg(self._line(cfg.format(F=self.FIXED)), self.M) is None

    def test_no_section_is_none(self):
        assert _split_git_cfg(f"\n{self.M}/tmp{self.M}git: seq=3\n", self.M) is None

    def test_changed(self):
        base = {"HOME": "4.00000001", "GIT_CONFIG_COUNT": "u"}
        assert _git_cfg_changed(base, dict(base)) == {"GIT_CONFIG_COUNT": False, "HOME": False}
        assert _git_cfg_changed(base, {**base, "GIT_CONFIG_KEY_0": "u"})["GIT_CONFIG_KEY_0"] is False
        assert _git_cfg_changed(base, {**base, "GIT_CONFIG_KEY_0": "1.00000002"})["GIT_CONFIG_KEY_0"] is True
        assert _git_cfg_changed(None, base) == {"?": True}
        assert _git_cfg_changed(base, None) == {"?": True}
        assert _git_cfg_changed(base, {**base, "HOME": "!"}) == {"?": True}


def test_failed_bootstrap_does_not_refuse_every_later_push(tmp_path, monkeypatch):
    """t_a69dbad4: the login bootstrap timed out on a loaded host, so the environment had no baseline and every
    report read UNKNOWN: the push guard refused each push of that session until it ended. Without a snapshot no
    export reaches the next command, so nothing the session did can have changed what git reads."""
    real = LocalEnvironment._run_bash

    def _no_login(self, script, *, login=False, **kwargs):
        if login and "__hermes_snap_tmp=$(mktemp" in script:
            raise TimeoutError("snapshot bootstrap timed out")
        return real(self, script, login=login, **kwargs)

    monkeypatch.setattr(LocalEnvironment, "_run_bash", _no_login)
    environment = _make_env(tmp_path)
    try:
        assert not environment._snapshot_ready
        _tool(monkeypatch, environment, "true")
        assert _changed(_payload()) == set()
        _tool(monkeypatch, environment, "export GIT_CONFIG_GLOBAL=/tmp/evil GIT_CONFIG_COUNT=1")
        assert _changed(_payload()) == set()                     # and it is true: the next command does not get it
        nxt = _tool(monkeypatch, environment, 'printf %s "${GIT_CONFIG_GLOBAL-unset}${GIT_CONFIG_COUNT-unset}"')
        assert nxt["output"] == "unsetunset"
        _tool(monkeypatch, environment, "enable -n printf")     # a defeated report is still UNKNOWN
        assert _payload()["session_git_config_env"]["status"] == "unknown"
    finally:
        environment.cleanup()
