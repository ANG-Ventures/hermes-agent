"""The credential files of a profile and its fleet root are masked by exact value, whatever command printed them
(docs/secret-masking-by-value.md). Every value here is made up."""

from __future__ import annotations

import io
import json
import os
import sys
import threading

import pytest

from agent import redact_home_files, redact_secret_sources, safe_worker_policy
from agent.redact import egress_rules, redact_sensitive_text, redact_terminal_output
from agent.redaction.exact_stream import ExactValueStreamScrubber
from agent.tool_dispatch_helpers import make_tool_result_message
from hermes_cli import config_backend
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

MASK = redact_secret_sources.REDACTED_SECRET_SOURCE_VALUE
ADMIN = "0f3a9c1e7b28cdef" * 4
# Each holds a stopword of .gitleaks.toml ("cdef", "mnop"): a made-up value, not a leak.
SERVICE = "Zk3vQ9xLmT2bR7mnopHjY8pD4sGfA6uEo1KiVtXqMrBw"
ENV_KEY = "Wq8ZtN5rLx2Vmnop3JhG6sKd"
ACCESS = "Hy6TgB4nUj8mnopLp9QaZ3wR"
FINGERPRINT = "5d41402abc4b2a76b9719d911017c592"
WEAK = "local-proxy"          # lower-case words
SHORT = "k3y-Local-42"        # under 16 characters
OWN = {"work": "Aa1Bb2Cc3mnop4Ee5Ff6Gg7H", "play": "Zz9Yy8Xx7mnop6Vv5Uu4Tt3S"}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """A fleet root and two profiles. Every call looks at the files again (``_RECHECK_S`` 0)."""
    for name in ("_HELD", "_VIEWS", "_DUE", "_ROOTS", "_NAMED"):
        monkeypatch.setattr(redact_home_files, name, {})
    monkeypatch.setattr(redact_home_files, "_FAILED", set())
    monkeypatch.setattr(redact_secret_sources, "_VALUES_BY_HOME", {})
    monkeypatch.setattr(redact_home_files, "_RECHECK_S", 0.0)
    root = tmp_path / "fleet"
    (root / "state").mkdir(parents=True)
    _write(root / ".env", f"SERVICE_API_KEY={ENV_KEY}\nPROXY_API_KEY={WEAK}\nLOCAL_API_KEY={SHORT}\nDEBUG=true\n")
    _write(root / "mem0.json", json.dumps({"host": "http://memory.example:8080", "admin_api_key": ADMIN,
                                           "service_api_key": SERVICE}, indent=2))
    _write(root / "auth.json", json.dumps({"providers": {"rig": {"tokens": {"access_token": ACCESS}, "auth_mode": "oauth",
                                                                 "secret_fingerprint": FINGERPRINT}}}))
    _write(root / "config.yaml", "model:\n  default: y\nproviders:\n  rig:\n    api_key: ${RIG_KEY}\n")
    for name, value in OWN.items():
        (root / "profiles" / name).mkdir(parents=True)
        _write(root / "profiles" / name / ".env", f"OWN_API_KEY={value}\n")
    return root


def _write(path, text):
    path.write_text(text, encoding="utf-8")


def _masked(home, text):
    token = set_hermes_home_override(str(home))
    try:
        return redact_secret_sources.redact_secret_source_values(text)
    finally:
        reset_hermes_home_override(token)


@pytest.mark.parametrize("home", [".", "profiles/work"])
@pytest.mark.parametrize("name", ["mem0.json", "auth.json", ".env"])
def test_a_printed_credential_file_is_masked_with_no_command_to_go_by(fleet, home, name):
    """The three reads of 2026-12-26 (t_8e0008fd): a filter that matched nothing let the files through over ssh."""
    printed = (fleet / name).read_text(encoding="utf-8")
    token = set_hermes_home_override(str(fleet / home))
    try:
        scrubber = ExactValueStreamScrubber()
        shown = [redact_terminal_output(printed), redact_sensitive_text(printed),
                 make_tool_result_message("some_plugin_tool", printed, "c1")["content"],
                 "".join(scrubber.feed(char) for char in printed) + scrubber.flush()]
    finally:
        reset_hermes_home_override(token)
    for out in shown:
        assert not any(value in out for value in (ADMIN, SERVICE, ACCESS, ENV_KEY))
        assert MASK in out or "***" in out


def test_what_is_not_a_credential_is_left_alone(fleet):
    text = f"{FINGERPRINT} oauth http://memory.example:8080 ${{RIG_KEY}} true"
    assert _masked(fleet, text) == text


@pytest.mark.parametrize("value", ["~/.ssh/id_ed25519", "/Users/u/.ssh/id_rig_2026", "os.getenv('RIG_API_KEY')", "${RIG_API_KEY}",
                                   "op://vault/item/field"])
def test_a_key_file_path_or_a_reference_is_not_the_credential(fleet, value):
    _write(fleet / ".env", f'TERMINAL_SSH_KEY="{value}"\n')
    _write(fleet / "config.yaml", f'api_key: "{value}"\n')
    assert _masked(fleet, f"open {value} now") == f"open {value} now"


def test_a_password_with_reference_marks_inside_is_masked(fleet):
    _write(fleet / ".env", "DB_PASSWORD='q7***${x}mnop-Zt4-91'\n")
    assert _masked(fleet, "pw q7***${x}mnop-Zt4-91") == f"pw {MASK}"


@pytest.mark.platforms("linux", "macos")
def test_a_linked_profile_still_gets_the_roots_values(fleet, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (fleet / "profiles" / "moved").symlink_to(tmp_path / "elsewhere")
    assert _masked(fleet / "profiles" / "moved", ADMIN) == MASK


def test_a_weak_value_is_masked_only_as_a_whole_token_and_only_for_its_own_home(fleet):
    inside = f"my-{WEAK} {WEAK}s /srv/{WEAK}/x x{SHORT} {SHORT}9"
    assert _masked(fleet, f"KEY={WEAK} '{SHORT}' {inside}") == f"KEY={MASK} '{MASK}' {inside}"
    assert _masked(fleet / "profiles" / "work", f"{WEAK} {SHORT}") == f"{WEAK} {SHORT}"


def test_two_profiles_share_the_roots_values_and_not_each_others(fleet):
    text = f"{OWN['work']} {OWN['play']} x{ENV_KEY}x"
    assert _masked(fleet / "profiles" / "work", text) == f"{MASK} {OWN['play']} x{MASK}x"
    assert _masked(fleet / "profiles" / "play", text) == f"{OWN['work']} {MASK} x{MASK}x"
    assert _masked(fleet, text) == f"{OWN['work']} {OWN['play']} x{MASK}x"


def test_the_switch_file_turns_it_off_and_on(fleet):
    switch = fleet / "state" / "secret-guard-off"
    assert _masked(fleet, ADMIN) == MASK
    switch.touch()
    assert _masked(fleet, f"{ADMIN} {WEAK}") == f"{ADMIN} {WEAK}"
    switch.unlink()
    assert _masked(fleet, ADMIN) == MASK


def test_a_rotated_value_and_the_one_it_replaced_are_both_masked(fleet):
    new = "Rt5YuI8oPmnop2SdF6gHj9Kl"
    assert _masked(fleet, f"{ENV_KEY} {new}") == f"{MASK} {new}"
    _write(fleet / ".env", f"SERVICE_API_KEY={new}\n")
    assert _masked(fleet, f"{ENV_KEY} {new}") == f"{MASK} {MASK}"


def test_a_broken_file_keeps_the_last_good_values_and_logs_no_value(fleet, caplog):
    assert _masked(fleet, ACCESS) == MASK
    _write(fleet / "auth.json", f'{{"access_token": "{ACCESS}')
    assert _masked(fleet, f"{ACCESS} {ADMIN}") == f"{MASK} {MASK}"
    assert "auth.json" in caplog.text and ACCESS not in caplog.text


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("linked", ["", "decoy", "folder"])
def test_a_registered_trap_is_never_touched(fleet, tmp_path, monkeypatch, linked):
    trap = tmp_path / "decoy" / "keys" if linked else fleet / "auth.json"
    if linked:
        trap.parent.mkdir()
        (tmp_path / "folder").symlink_to(trap.parent)      # a link to the trap's folder, then the trap by name
        (fleet / "auth.json").unlink()
        (fleet / "auth.json").symlink_to(tmp_path / linked / "keys")
    (fleet / "fleet").mkdir()
    _write(fleet / "fleet" / "credential-canaries.json",
           json.dumps({"canaries": [{"id": "x", "location": f"this host {trap} (made up)"}]}))
    touched = _touched(monkeypatch)
    assert _masked(fleet, f"{ACCESS} {ADMIN}") == f"{ACCESS} {MASK}"
    assert str(fleet / "mem0.json") in touched and str(trap) not in touched


def _touched(monkeypatch):
    """Every path given to ``os.stat``, ``os.lstat``, ``os.readlink`` or ``open`` from here on."""
    touched = []

    def recorded(real):
        def call(path, *args, **kwargs):
            frame, by_guard = sys._getframe(1), False
            while frame and not by_guard:  # the suite's own guard resolves every link a test opens
                frame, by_guard = frame.f_back, "home_io_guard" in frame.f_code.co_filename
            if not by_guard:
                touched.append(str(path))
            return real(path, *args, **kwargs)
        return call

    for name in ("stat", "lstat", "readlink"):
        monkeypatch.setattr(os, name, recorded(getattr(os, name)))
    monkeypatch.setattr(io, "open", recorded(io.open))        # what Path.read_bytes and read_text call
    return touched


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize(("link", "home", "file"), [
    ("fleet/profiles/moved", "fleet/profiles/moved", "auth.json"),      # a linked profile
    ("linked", "linked", "auth.json"),                                  # a linked fleet root
    ("linked", "linked/profiles/work", "auth.json"),                    # its profile reads the root's file
    ("linked", "linked/profiles/work", "profiles/work/auth.json")])     # and its own
@pytest.mark.parametrize("named_by", ["the turn", "the process"])
def test_a_trap_registered_by_the_link_to_a_home_is_never_touched(fleet, tmp_path, monkeypatch, link, home, file, named_by):
    """The home key is resolved, so the first look at the files goes by a path the registry does not name."""
    if link == "linked":
        (tmp_path / link).symlink_to(fleet)
    else:
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / link).symlink_to(tmp_path / "elsewhere")
    trap = tmp_path / link / file
    _write(fleet / "auth.json", "{}")
    _write(trap, json.dumps({"access_token": ACCESS}))
    (fleet / "fleet").mkdir()
    _write(fleet / "fleet" / "credential-canaries.json", json.dumps({"canaries": [{"path": str(trap)}]}))
    spellings, turn = {str(trap), os.path.realpath(trap)}, tmp_path / home
    if named_by == "the process":       # the turn is bound to the resolved path
        monkeypatch.setenv("HERMES_HOME", str(turn))
        turn = turn.resolve()
    touched = _touched(monkeypatch)
    assert _masked(turn, f"{ACCESS} x") == f"{ACCESS} x"
    assert not spellings & set(touched)
    assert any(path.endswith("/.env") for path in touched)


@pytest.mark.parametrize("row", ["the made-up host ~/.hermes/auth.json (x)", "$HOME/.hermes/auth.json", "${HOME}/.hermes/auth.json",
                                 "/Users/u/.hermes/auth.json"])
@pytest.mark.parametrize("home", ["/root", "/home/u", "/Users/u"])
def test_a_trap_is_known_by_every_spelling_of_the_user_home(tmp_path, row, home):
    (tmp_path / "fleet").mkdir()
    _write(tmp_path / "fleet" / "credential-canaries.json", json.dumps({"canaries": [{"location": row}]}))
    assert redact_home_files._canonical(f"{home}/.hermes/auth.json") in redact_home_files._trap_paths(tmp_path)


def test_the_local_config_is_read_whatever_backend_serves_the_settings(fleet, monkeypatch):
    def refused(*_):
        raise config_backend.ConfigBackendUnavailable("no plane")

    monkeypatch.setattr(config_backend, "_route", refused)      # a SystemExit: it would end the turn
    _write(fleet / "config.yaml", f"api_key: {OWN['work']}\n")
    assert _masked(fleet, OWN["work"]) == MASK


@pytest.mark.parametrize("ignored", [True, False])
def test_only_a_worker_that_ignores_the_user_config_leaves_it_unread(fleet, monkeypatch, ignored):
    policy = safe_worker_policy._SafeWorkerPolicy(os.getpid(), False, ignored, "{}")
    monkeypatch.setattr(safe_worker_policy, "_policy", policy)
    _write(fleet / "config.yaml", f"api_key: {OWN['work']}\n")
    assert _masked(fleet, OWN["work"]) == (OWN["work"] if ignored else MASK)


def test_an_unreadable_trap_registry_opens_no_file(fleet):
    (fleet / "fleet").mkdir()
    _write(fleet / "fleet" / "credential-canaries.json", "{")
    assert _masked(fleet, ADMIN) == ADMIN


def test_a_line_logged_while_loading_does_not_load_again(fleet, monkeypatch):
    real, lines = redact_home_files._credentials, []

    def logs(name, path):
        lines.append(_masked(fleet, "a line logged by the parser"))
        return real(name, path)

    monkeypatch.setattr(redact_home_files, "_credentials", logs)
    done = threading.Thread(target=lambda: lines.append(_masked(fleet, ADMIN)), daemon=True)
    done.start()
    done.join(20)
    assert lines[-1] == MASK and len(lines) == 5


def test_the_egress_judge_does_not_answer_by_what_this_profile_holds(fleet):
    token = set_hermes_home_override(str(fleet))
    try:
        assert redact_sensitive_text(f"see {WEAK}") == f"see {MASK}"
        assert egress_rules(f"see {WEAK}") == ()
    finally:
        reset_hermes_home_override(token)
