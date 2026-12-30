"""A ``host:`` pin names the operator host by role: the fleet-hosts row whose ``lifecycle.profile`` is ``dispatcher``
(t_82f5f76c). hermes-home's ``kanban_pool_lint._studio_pin_words`` reads the same field; the expected words below are
its answer: the constants, plus the dispatcher row's id and aliases."""
import json
import logging
import socket

import pytest

from hermes_cli import kanban_admit, kanban_coordinator, kanban_pause_hold
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_worker_pool as kwp

ALIASES = {
    "mac-studio": ["studio", "mac-studio-m3u", "local"],
    "ops-9": ["ops", "ops-9.lan"],
    "ace-ai": ["aceai"],
    "ace-media": ["ace-media-ubuntu"],
}
CONSTANTS = {"studio", "mac-studio", "local"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "elsewhere-box")
    monkeypatch.setattr(kwp, "_operator_warned", set(), raising=False)
    (tmp_path / "fleet").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "fleet" / kwp.SIDECAR_FILE).write_text(json.dumps({"hosts": {"ace-ai": {}, "ace-media": {}}}))
    (tmp_path / "fleet" / kwp.CI_HOSTS_FILE).write_text(json.dumps({"hosts": {
        "studio": {"ssh_alias": None, "transport": "local", "host_label": "studio"},
        "ace-ai": {"ssh_alias": "ace-ai", "transport": "ssh", "host_label": "ace-ai"}}}))
    return tmp_path


def _table(home, *dispatchers, **extra):
    hosts = {h: {"aliases": al, "lifecycle": {"profile": "dispatcher" if h in dispatchers else "work"}}
             for h, al in ALIASES.items()}
    (home / "config" / kwp.FLEET_HOSTS_FILE).write_text(json.dumps({"hosts": hosts, **extra}))


def _studio_pins(home):
    aliases = kwp.pin_aliases(home / "fleet")
    return {w for w in {*ALIASES, *(a for al in ALIASES.values() for a in al)}
            if kwp.resolve_pin(f"host: {w}\nwork", (), aliases)[0] == kwp.PIN_STUDIO}


@pytest.mark.parametrize("operator", list(ALIASES))
def test_a_pin_to_the_dispatcher_row_is_the_operator_pin_whichever_host_it_is(home, operator):
    _table(home, operator)
    assert _studio_pins(home) == CONSTANTS | {operator, *ALIASES[operator]}


def test_a_card_pinned_to_a_moved_dispatcher_stays_with_the_dispatcher(home):
    _table(home, "ops-9")
    aliases = kwp.pin_aliases(home / "fleet")
    pool = kwp.PoolConfig(hosts=("ace-ai", "ace-media"), profiles=("alpha",), pin_aliases=aliases)
    assert kwp.portable(workspace_kind="scratch", workspace_has_content=False, assignee="alpha",
                        body="host: ops-9\n", pool=pool) == (False, "host_studio", None)
    assert kanban_admit.canonical_host("ops", pool, home / "fleet") == kanban_admit.LOCAL
    assert aliases["aceai"] == "ace-ai"


@pytest.mark.parametrize("broken", ["none", "two", "other_hosts", "garbage", "absent"])
def test_a_table_without_one_dispatcher_keeps_the_mac_and_warns_once(home, caplog, broken):
    _table(home, "mac-studio")
    today = kwp.pin_aliases(home / "fleet")
    path = home / "config" / kwp.FLEET_HOSTS_FILE
    if broken == "garbage":
        path.write_text("{")
    elif broken == "absent":
        path.unlink()
    elif broken == "other_hosts":
        _table(home, "ops-9", other_hosts={"haos": {"lifecycle": {"profile": "dispatcher"}}})
    else:
        _table(home, *(("ops-9", "ace-ai") if broken == "two" else ()))
    with caplog.at_level(logging.WARNING, logger=kwp.__name__):
        got = [kwp.pin_aliases(home / "fleet") for _ in range(3)]
    if broken not in ("garbage", "absent"):  # an unreadable table never gave aliases
        assert got == [today] * 3
    assert _studio_pins(home) >= CONSTANTS and "ops-9" not in _studio_pins(home)
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_one_machine_with_no_fleet_files_is_not_warned(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=kwp.__name__):
        assert kwp.pin_aliases(tmp_path / "fleet") == {}
    assert not caplog.records


def test_which_computer_a_name_is_does_not_follow_the_role(home, monkeypatch):
    """kanban_coordinator asks about machines: a pool host that dispatches is still that pool host, and two names of
    the Mac stay one computer after the dispatcher has left it."""
    _table(home, "ace-ai")
    monkeypatch.setattr(socket, "gethostname", lambda: "aceai")
    assert kanban_coordinator.own_pool_host(home) == "ace-ai"
    assert kanban_coordinator.same_host("mac-studio", "mac-studio-m3u", home)


def test_a_pause_hold_on_a_pool_host_that_dispatches_still_holds_its_aliases(home, monkeypatch):
    """The hold is on a machine; ``build-alias`` is only in ci-hosts.json, so the alias map alone can name it."""
    _table(home, "ace-ai")
    (home / "fleet" / kwp.ROLES_FILE).write_text(json.dumps({"hosts": {}}))
    (home / "fleet" / kwp.CI_HOSTS_FILE).write_text(json.dumps({"hosts": {
        "ace-ai": {"ssh_alias": "build-alias", "transport": "ssh", "host_label": "ace-ai"}}}))
    monkeypatch.setattr(kb, "kanban_home", lambda: home)
    assert kwp.pin_aliases(home / "fleet")["build-alias"] == kwp.PIN_STUDIO
    assert kanban_pause_hold.pinned_to("host: build-alias\nwork", "ace-ai", {})


def test_a_pool_host_that_dispatches_is_still_a_named_and_reachable_machine(home):
    _table(home, "ace-media")
    fleet = home / "fleet"
    pool = kwp.PoolConfig(hosts=("ace-ai", "ace-media"), pin_aliases=kwp.pin_aliases(fleet),
                          machine_aliases=kwp.pin_aliases(fleet, role=False))
    assert pool.pin_aliases["ace-media-ubuntu"] == kwp.PIN_STUDIO
    assert kwp.body_host_targets("work on ace-media-ubuntu now", pool) == ("ace-media",)
