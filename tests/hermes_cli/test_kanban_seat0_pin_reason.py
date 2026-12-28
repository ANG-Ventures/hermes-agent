"""--pin-sub onto the owner's seat needs a reason the lane cache audit honours (t_7a440fc1).

The daily lane cache audit (hermes-skills llm-subscriptions/sub-lane-cache-audit/
scripts/lane-cache-audit.py, RULING_RE) exempts a claude-apx-0 card pin only when
its reason names the owner and a ruling. 32 deliberate pins reading
"approved security-lab seat (Discord <id>)" paged RED daily as leakage. The writers
(create --pin-sub, set-model --pin-sub) now refuse such a reason. The example
strings below are pinned verbatim on the audit side too
(scripts/test_lane_cache_audit_pin_reason.py); change both together.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_provider_health as ph
from hermes_cli.model_policy import (
    PERSONAL_SEAT_PIN_REASON_EXAMPLE,
    personal_seat_pin_reason_error,
)

pytestmark = pytest.mark.usefixtures("lane_names")

OPUS = "claude-opus-5-5"

# Shared with hermes-skills scripts/test_lane_cache_audit_pin_reason.py.
ACCEPTED = [
    "Ace Discord 1580367843327873079: Ares build runs on the Opus seat 0",
    "Ace Discord 1578830351311311032: approved security-lab seat",
    "owner ruling 2026-09-27: last-resort pin",
    "per Ace's ruling in #apollo",
]
REFUSED = [
    "approved security-lab seat (Discord 1578830351311311032)",
    "last resort",
    "Ace asked for it",
    "Ace; Discord 1578830351311311032",
    "Discord 1578830351311311032 from Ace",
]


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    reg = tmp_path / "usage-registry.json"
    reg.write_text(json.dumps({"subs": [
        {"key": "local", "enabled": True, "pool_enabled": False},
        {"key": "sub-vps-3", "enabled": True, "pool_enabled": True},
    ]}), encoding="utf-8")
    monkeypatch.setattr(ph, "_usage_registry_path", lambda: reg)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    getattr(ph, "_PROBE_STATE", {}).clear()
    kb.init_db()
    (home / "config.yaml").write_text(
        "providers:\n"
        "  claude-apx-0:\n    base_url: http://127.0.0.1:9/v1\n    api_key: t\n"
        "  claude-apx-3:\n    base_url: http://127.0.0.1:9/v1\n    api_key: t\n",
        encoding="utf-8",
    )
    yield home
    getattr(ph, "_PROBE_STATE", {}).clear()


def _cli(cmd: str, capsys) -> str:
    out = kc.run_slash(cmd)
    cap = capsys.readouterr()
    return (out or "") + cap.out + cap.err


def _created_id(text: str) -> str:
    return re.search(r"t_[0-9a-f]+", text).group(0)


@pytest.mark.parametrize("reason", ACCEPTED)
def test_predicate_accepts_owner_ruling(reason):
    assert personal_seat_pin_reason_error(OPUS, "claude-apx-0", reason) is None
    assert personal_seat_pin_reason_error(f"claude-apx-0/{OPUS}", None, reason) is None


@pytest.mark.parametrize("reason", REFUSED)
def test_predicate_refuses_and_prints_the_form(reason):
    err = personal_seat_pin_reason_error(OPUS, "claude-apx-0", reason)
    assert err and "Ace Discord <id>: <why>" in err and PERSONAL_SEAT_PIN_REASON_EXAMPLE in err
    assert personal_seat_pin_reason_error(OPUS, "CLAUDE-APX-0", reason)


@pytest.mark.parametrize("provider", ["claude-apx-3", "claude-bpx-3", "claude-apr"])
def test_other_subs_keep_any_reason(provider):
    assert personal_seat_pin_reason_error(OPUS, provider, "last resort") is None


def test_create_refuses_unhonoured_reason_and_writes_nothing(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="personal seat"):
            kb.create_task(conn, title="x", assignee="daedalus-opus", model_override=OPUS,
                           provider_override="claude-apx-0", pin_sub_reason=REFUSED[0])
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        tid = kb.create_task(conn, title="x", assignee="daedalus-opus", model_override=OPUS,
                             provider_override="claude-apx-0", pin_sub_reason=ACCEPTED[0])
        assert kb.get_task(conn, tid).pin_sub_reason == ACCEPTED[0]


def test_set_model_override_refuses_unhonoured_reason(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="daedalus-opus")
        with pytest.raises(ValueError, match="personal seat"):
            kb.set_model_override(conn, tid, OPUS, "claude-apx-0", pin_sub_reason=REFUSED[0])
        assert kb.get_task(conn, tid).provider_override is None
        kb.set_model_override(conn, tid, OPUS, "claude-apx-0", pin_sub_reason=ACCEPTED[0])
        assert kb.get_task(conn, tid).pin_sub_reason == ACCEPTED[0]


def test_cli_create_pin_sub(kanban_home, capsys):
    out = _cli(f"--board default create 'x' --assignee daedalus-opus --model {OPUS} "
               f"--provider claude-apx-0 --pin-sub '{REFUSED[0]}'", capsys)
    assert "personal seat" in out and "Ace Discord <id>: <why>" in out, out
    with kb.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    out = _cli(f"--board default create 'x' --assignee daedalus-opus --model {OPUS} "
               f"--provider claude-apx-0 --pin-sub '{ACCEPTED[0]}'", capsys)
    with kb.connect() as conn:
        assert kb.get_task(conn, _created_id(out)).pin_sub_reason == ACCEPTED[0], out


def test_cli_set_model_pin_sub(kanban_home, capsys):
    tid = _created_id(_cli("--board default create 'x' --assignee daedalus-opus", capsys))
    out = _cli(f"set-model {tid} --provider claude-apx-0 --model {OPUS} "
               f"--pin-sub '{REFUSED[0]}'", capsys)
    assert "personal seat" in out and PERSONAL_SEAT_PIN_REASON_EXAMPLE in out, out
    with kb.connect() as conn:
        assert kb.get_task(conn, tid).provider_override is None
    _cli(f"set-model {tid} --provider claude-apx-0 --model {OPUS} --pin-sub '{ACCEPTED[0]}'",
         capsys)
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
    assert (task.provider_override, task.pin_sub_reason) == ("claude-apx-0", ACCEPTED[0])
