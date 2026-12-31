"""Every lane that pins one Claude seat needs a stated reason, and no picker offers one (ontology A1 L5).

Owner ruling (Ace, Discord 1586254259731697754): a card or a scheduled job on any one-seat Claude lane
states why; a person's own ``/model`` choice is never asked. The lane names, and what each one is, come from
the frozen table in tests/agent/fixtures/lane_answers.json.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent import lane_facts
from cron import jobs
from tools import cronjob_tools as ct
from hermes_cli import inventory
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_provider_health as ph
from hermes_cli import model_policy as mp
from hermes_cli import model_switch, model_switch_providers
from hermes_cli.cron import cron_command
from hermes_cli.subcommands.cron import build_cron_parser

pytestmark = pytest.mark.usefixtures("lane_names")

_FACTS = json.loads((Path(__file__).parents[1] / "agent" / "fixtures" / "lane_answers.json")
                    .read_text(encoding="utf-8"))["facts"]
PINS = sorted(n for n, f in _FACTS.items() if f["face"] == "pin")
POOLS = sorted(n for n, f in _FACTS.items() if f["face"] == "pool")
OPUS = "claude-opus-5-5"
SOON = (datetime.now(timezone.utc) + timedelta(days=3650)).isoformat()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "usage-registry.json"

    def write(**seat_7):
        path.write_text(json.dumps({"subs": [
            {"key": "local", "enabled": True}, {"key": "sub-vps-7", "enabled": True, **seat_7},
            {"key": "sub-vps-26", "enabled": True, "seat_name": "s"}]}), encoding="utf-8")

    write()
    monkeypatch.setattr(ph, "_usage_registry_path", lambda: path)
    write.path = path
    return write


@pytest.fixture
def board(tmp_path, monkeypatch, registry):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect() as conn:
        yield conn


@pytest.fixture
def cron_store(tmp_path, monkeypatch, registry):
    monkeypatch.setattr(jobs, "_require_known_job_route", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_resolve_stored_model_pair", lambda m, p: (m, p))
    with jobs.use_cron_store(tmp_path / "cron"):
        yield
    ct.set_current_agent_model(None, None)


def _tool(**args):
    return json.loads(ct._cronjob_handler({"schedule": "every 2h", "prompt": "Check", **args}))


# ── cards ─────────────────────────────────────────────────────────────────


def test_card_on_a_local_pin_needs_a_reason(board):
    with pytest.raises(ValueError, match="claude-alx-7.*claude-alr.*--pin-sub"):
        kb.create_task(board, title="x", assignee="argus", model_override=OPUS, provider_override="claude-alx-7")
    tid = kb.create_task(board, title="x", assignee="argus", model_override=OPUS,
                         provider_override="claude-alx-7", pin_sub_reason="cache test on seat 7")
    task = kb.get_task(board, tid)
    assert (task.provider_override, task.pin_sub_reason) == ("claude-alx-7", "cache test on seat 7")


@pytest.mark.parametrize("pin", PINS)
def test_every_pin_needs_a_reason_and_is_admitted_with_one(registry, pin):
    assert "--pin-sub" in mp.pinned_sub_provider_error(OPUS, pin)
    assert mp.pinned_sub_provider_error(f"{pin}/{OPUS}", None)
    assert mp.pinned_sub_provider_error(OPUS, pin, pin_sub_reason="why") is None
    assert mp.pin_sub_arg_error(OPUS, pin, "why") is None


@pytest.mark.parametrize("pool", [*POOLS, "openai-codex", "claude-duet", None])
def test_a_pool_needs_none(registry, pool):
    assert mp.pinned_sub_provider_error(OPUS, pool) is None
    assert "single-sub route" in mp.pin_sub_arg_error(OPUS, pool, "why")


def test_old_names_stay_refused_with_a_reason(registry):
    for alias in ("claude-api-proxy", "claude-bridge", "claude-api-proxy-f7"):
        assert alias in mp.pinned_sub_provider_error(OPUS, alias, pin_sub_reason="why")


def test_the_registry_row_is_the_seat_of_the_lane(registry):
    registry(enabled=False)
    assert "sub-vps-7 is disabled" in mp.sub_pin_admission_error("claude-alxf-7")
    assert mp.sub_pin_admission_error("claude-alx-s") is None        # seat s is sub-vps-26
    assert "sub-vps-9 is not in" in mp.sub_pin_admission_error("claude-dtlx-9")
    registry.path.write_text("{not json", encoding="utf-8")
    assert "fail closed" in mp.sub_pin_admission_error("claude-alx-7")


@pytest.mark.parametrize("pin", [p for p in PINS if p.endswith("-7")])
def test_burn_in_keeps_the_direct_family_off(registry, pin):
    registry(burn_in_until=SOON)
    error = mp.sub_pin_admission_error(pin)
    if _FACTS[pin]["family"] == "a":
        assert "burn-in" in error and "claude-bpx-7" in error
    else:
        assert error is None


@pytest.mark.parametrize("table", [None, {}])
def test_an_unreadable_lane_table_leaves_the_pins_guarded(monkeypatch, registry, table):
    """A home whose ``providers:`` serve a seat with no lane-names.json, or a broken one."""
    monkeypatch.setattr(lane_facts, "_lane_table", lambda: table)
    for pin in ("claude-bpx-7", "claude-apx-7", "claude-alx-7"):
        assert "--pin-sub" in mp.pinned_sub_provider_error(OPUS, pin)
        assert mp.pinned_sub_provider_error(OPUS, pin, pin_sub_reason="why") is None
    assert "sub-vps-9 is not in" in mp.pinned_sub_provider_error(OPUS, "claude-bpx-9", pin_sub_reason="why")
    assert mp.pinned_sub_provider_error(OPUS, "claude-apr") is None
    assert [mp.sub_pin_family_pool(p) for p in ("claude-bpx-7", "claude-apx-0")] == ["claude-bpr", "claude-apr"]


def test_a_letter_seat_is_guarded_without_a_lane_table(monkeypatch, registry):
    monkeypatch.setattr(lane_facts, "_lane_table", lambda: None)
    for route in ((OPUS, "claude-alx-s"), (f"claude-alx-s/{OPUS}", None), (f"claude-alx-s:{OPUS}", None)):
        assert "--pin-sub" in mp.pinned_sub_provider_error(*route)
        assert mp.pinned_sub_provider_error(*route, pin_sub_reason="why") is None
    # A letter name no registry row holds cannot be checked, so a reason does not admit it.
    assert "seat name 'q' is not in" in mp.pinned_sub_provider_error(OPUS, "claude-alx-q", pin_sub_reason="why")
    registry.path.write_text(json.dumps({"subs": [
        {"key": "sub-vps-26", "enabled": True, "seat_name": "s", "burn_in_until": SOON}]}), encoding="utf-8")
    assert "claude-bpx-26" in mp.pinned_sub_provider_error(OPUS, "claude-alx-s", pin_sub_reason="why")


def test_a_pin_of_no_pool_waits_when_asked_to_fall_back():
    assert "fallback=claude-alr;" in mp.sub_pin_comment("claude-alx-7", "r", fallback=True)
    assert "fallback=wait;" in mp.sub_pin_comment("claude-cpx-7", "r", fallback=True)


# ── pickers ───────────────────────────────────────────────────────────────


def _picker(monkeypatch, current, names=tuple(_FACTS)):
    rows = [{"slug": n, "name": n, "models": ["m"]} for n in names]
    monkeypatch.setattr(model_switch, "list_authenticated_providers", lambda **kw: rows)
    monkeypatch.setattr(model_switch_providers, "_with_local_runtime_row", lambda rows, *a, **kw: rows)
    monkeypatch.setattr(model_switch, "_apply_picker_preferences", lambda rows, **kw: rows)
    chat = model_switch.list_picker_providers(current_provider=current, include_moa=False)
    desktop = inventory._apply_desktop_picker_prefs(rows, current_provider=current)
    return [sorted(r["slug"] for r in out) for out in (chat, desktop)]


def test_the_pickers_hide_every_pin_but_the_current_one(monkeypatch, registry):
    assert _picker(monkeypatch, "claude-alr") == [POOLS, POOLS]
    shown = sorted([*POOLS, "claude-alx-7"])
    assert _picker(monkeypatch, "claude-alx-7") == [shown, shown]


@pytest.mark.parametrize("table", [True, False])
@pytest.mark.parametrize("alias", ["claude-bridge", "claude-api-proxy"])
def test_the_pickers_hide_a_pre_rename_alias_like_the_pin_it_is(monkeypatch, registry, alias, table):
    if not table:
        monkeypatch.setattr(lane_facts, "_lane_table", lambda: None)
    names = ("claude-alr", "claude-bridge", "claude-api-proxy")
    assert _picker(monkeypatch, "claude-alr", names) == [["claude-alr"]] * 2
    assert _picker(monkeypatch, alias, names) == [sorted(["claude-alr", alias])] * 2


# ── scheduled jobs ────────────────────────────────────────────────────────


@pytest.mark.parametrize("pin", ["claude-alx-7", "claude-apx-7", "claude-dtlx-7"])
def test_job_on_a_pin_needs_a_reason_and_keeps_it(cron_store, pin):
    spec = {"action": "create", "model": {"model": OPUS, "provider": pin}}
    refused = _tool(**spec)
    assert not refused["success"] and 'pin_sub_reason="<why>"' in refused["error"]
    assert jobs.load_jobs() == []
    assert _tool(**spec, pin_sub_reason="seat 7 only")["success"]
    (job,) = jobs.load_jobs()
    assert (job["provider"], job["model_repin_reason"]) == (pin, "seat 7 only")


@pytest.mark.parametrize("alias", ["claude-bridge", "claude-api-proxy"])
def test_a_job_on_a_pre_rename_alias_is_refused_with_or_without_a_reason(cron_store, alias):
    for reason in ({}, {"pin_sub_reason": "why"}):
        assert "pre-rename alias" in _tool(action="create", model={"model": OPUS, "provider": alias}, **reason)["error"]
    assert jobs.load_jobs() == []


def _cron_cli(*argv):
    parser = argparse.ArgumentParser(prog="hermes")
    build_cron_parser(parser.add_subparsers(dest="command"), cmd_cron=cron_command)
    return cron_command(parser.parse_args(["cron", *argv]))


def test_the_cron_command_takes_the_reason(cron_store, capsys):
    route = ["--model", OPUS, "--provider", "claude-alx-7"]
    assert _cron_cli("create", "every 2h", "Check", *route) == 1
    assert '--pin-sub "<reason>"' in capsys.readouterr().out
    assert jobs.load_jobs() == []
    assert _cron_cli("create", "every 2h", "Check", *route, "--pin-sub", "seat 7 only") == 0
    (job,) = jobs.load_jobs()
    assert (job["provider"], job["model_repin_reason"]) == ("claude-alx-7", "seat 7 only")
    capsys.readouterr()
    route[-1] = "claude-alx-26"
    assert _cron_cli("edit", job["id"], *route) == 1
    assert '--pin-sub "<reason>"' in capsys.readouterr().out
    assert _cron_cli("edit", job["id"], *route, "--pin-sub", "seat 26 now") == 0
    (job,) = jobs.load_jobs()
    assert (job["provider"], job["model_repin_reason"]) == ("claude-alx-26", "seat 26 now")


@pytest.mark.parametrize("default", [{"default_model": OPUS, "default_provider": "claude-bpr"}, {"default_model": "auto"}])
def test_a_provider_named_alone_is_judged_and_kept(cron_store, monkeypatch, default):
    """cron.default_* fill in the model; they never replace the provider the caller wrote."""
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"cron": default})
    why = ["--pin-sub", "seat test"]
    ct.set_current_agent_model("claude-bpr", OPUS)
    try:
        assert _cron_cli("create", "every 2h", "Check", "--provider", "claude-bridge", *why) == 1
        assert _cron_cli("create", "every 2h", "Check", "--provider", "claude-alx-7") == 1
        assert jobs.load_jobs() == []
        assert _cron_cli("create", "every 2h", "Check", "--provider", "claude-alx-7", *why) == 0
        assert _cron_cli("create", "every 2h", "Check") == 0
    finally:
        ct.set_current_agent_model(None, None)
    assert [(j["model"], j["provider"]) for j in jobs.load_jobs()] == [(OPUS, "claude-alx-7"), (OPUS, "claude-bpr")]


def test_auto_beside_a_pin_reason_is_refused(cron_store, capsys):
    """``auto`` drops the provider beside it, so the seat's reason would land on another route."""
    argv = ["create", "every 2h", "Check", "--model", "auto", "--provider", "claude-alx-7", "--pin-sub", "seat test"]
    assert _cron_cli(*argv) == 1
    assert "name the model" in capsys.readouterr().out
    assert jobs.load_jobs() == []


@pytest.mark.parametrize("live", [(None, None), ("claude-bpr", OPUS)])
def test_an_edit_to_auto_beside_a_provider_answers_as_create_does(cron_store, capsys, live):
    job = jobs.create_job(prompt="x", schedule="every 2h", model=OPUS, provider="claude-alr")
    auto = ["edit", job["id"], "--model", "auto", "--provider", "claude-alx-7"]
    ct.set_current_agent_model(*live)
    try:
        assert _cron_cli(*auto, "--pin-sub", "seat test") == 1
        assert "name the model" in capsys.readouterr().out
        kept = jobs.get_job(job["id"])
        assert (kept["model"], kept["provider"]) == (OPUS, "claude-alr")
        # Without a reason ``auto`` ignores the provider: the job never lands on that seat.
        assert _cron_cli(*auto) == 0
    finally:
        ct.set_current_agent_model(None, None)
    moved = jobs.get_job(job["id"])
    assert (moved["provider"], moved["model"]) == live


def test_a_job_on_the_owners_seat_needs_a_reason_that_names_the_ruling(cron_store, capsys):
    """The rule cards have (t_7a440fc1), for the job's own route and for its fallback chain."""
    seat, good = ["--model", OPUS, "--provider", "claude-apx-0"], "Ace Discord 1580367843327873079: seat 0 test"
    assert _cron_cli("create", "every 2h", "Check", *seat, "--pin-sub", "last resort") == 1
    assert "owner's personal seat" in capsys.readouterr().out
    assert jobs.load_jobs() == []
    assert _cron_cli("create", "every 2h", "Check", *seat, "--pin-sub", good) == 0
    job = jobs.create_job(prompt="x", schedule="every 2h", model=OPUS, provider="claude-alr")
    assert _cron_cli("edit", job["id"], *seat, "--pin-sub", "last resort") == 1
    spare = {"fallback": [{"provider": "claude-apx-0", "model": OPUS}]}
    with pytest.raises(ValueError, match="owner's personal seat"):
        jobs.update_job(job["id"], {**spare, "model_repin_reason": "spare"})
    assert jobs.update_job(job["id"], {**spare, "model_repin_reason": good})["fallback"] == spare["fallback"]
    # A new reason replaces the ruling, so it is judged on a kept route too (Prism cbfedb28b637).
    for kept in jobs.load_jobs():
        assert _cron_cli("edit", kept["id"], "--name", "renamed", "--pin-sub", "last resort") == 1
        assert _cron_cli("edit", kept["id"], "--name", "renamed") == 0
        assert jobs.get_job(kept["id"])["model_repin_reason"] == good


def test_moving_a_job_onto_a_pin_needs_a_reason(cron_store):
    job = jobs.create_job(prompt="x", schedule="every 2h", model=OPUS, provider="claude-alr")
    move = {"action": "update", "job_id": job["id"], "model": {"model": OPUS, "provider": "claude-alx-7"}}
    assert "pin_sub_reason" in _tool(**move)["error"]
    with pytest.raises(ValueError, match="claude-bpx-7"):
        jobs.update_job(job["id"], {"fallback": [{"provider": "claude-bpx-7", "model": OPUS}]})
    assert jobs.get_job(job["id"])["provider"] == "claude-alr"
    assert _tool(**move, pin_sub_reason="seat 7 only")["success"]
    assert jobs.get_job(job["id"])["provider"] == "claude-alx-7"
    # The reason was for seat 7, not for the next seat.
    move["model"]["provider"] = "claude-alx-26"
    assert "pin_sub_reason" in _tool(**move)["error"]


def test_making_a_fallback_seat_the_primary_needs_a_reason(cron_store):
    """A fallback seat is tried when the pool fails; a primary seat on every run."""
    job = jobs.create_job(prompt="x", schedule="every 2h", model=OPUS, provider="claude-alr")
    jobs.update_job(job["id"], {"fallback": [{"provider": "claude-alx-7", "model": OPUS}],
                                "model_repin_reason": "spare seat"})
    with pytest.raises(ValueError, match="claude-alx-7.*pin_sub_reason"):
        jobs.update_job(job["id"], {"provider": "claude-alx-7"})
    promoted = jobs.update_job(job["id"], {"provider": "claude-alx-7", "model_repin_reason": "seat 7 only"})
    assert promoted["provider"] == "claude-alx-7"
    # Back to a fallback it is used less, so nothing is asked.
    assert jobs.update_job(job["id"], {"provider": "claude-alr"})["provider"] == "claude-alr"


def test_a_stored_job_keeps_its_pin(cron_store):
    job = jobs.create_job(prompt="x", schedule="every 2h", model=OPUS, provider="claude-alr")
    (stored,) = jobs.load_jobs()
    jobs.save_jobs([{**stored, "provider": "claude-alx-7"}])         # written before the rule
    assert jobs.update_job(job["id"], {"prompt": "y", "model": "claude-sonnet-5-5",
                                       "provider": "claude-alx-7"})["provider"] == "claude-alx-7"
    assert jobs.pause_job(job["id"])["provider"] == "claude-alx-7"


def test_a_script_job_runs_on_no_route(cron_store):
    job = {"no_agent": True, "provider": "claude-alx-7", "model": OPUS}
    assert mp.pinned_job_route_error(job, None) is None
    assert mp.pinned_job_route_error({**job, "no_agent": False}, None, job)


@pytest.mark.parametrize("model, own", [
    (f"claude-dtlx-7/{OPUS}", True), (f"claude-dtlx-7:{OPUS}", True), ("claude-sonnet-v1:0", False),
    (OPUS, False), (f"anthropic/{OPUS}", False), (None, False)])
def test_which_models_name_their_own_lane(model, own):
    assert mp.model_names_claude_route(model) is own


@pytest.mark.parametrize("live", ["claude-alx-7", None])
def test_a_model_that_names_its_lane_keeps_it(cron_store, monkeypatch, live):
    """Neither the chat's pool nor the main provider replaces the lane the caller wrote."""
    from hermes_cli import config

    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"provider": "claude-alr"}})
    monkeypatch.setattr(jobs, "_resolve_stored_model_pair",
                        lambda m, p: (m.split("/")[-1], p or (m.split("/")[0] if "/" in m else None)))
    ct.set_current_agent_model(live, OPUS)
    spec = {"model": {"model": f"claude-dtlx-7/{OPUS}"}}
    assert "claude-dtlx-7" in _tool(action="create", **spec)["error"]
    assert _tool(action="create", model={"model": f"claude-btpr/{OPUS}"})["success"]
    (job,) = jobs.load_jobs()
    assert (job["provider"], job["model"]) == ("claude-btpr", OPUS)
    move = {"action": "update", "job_id": job["id"], **spec}
    assert "claude-dtlx-7" in _tool(**move)["error"]
    assert _tool(**move, pin_sub_reason="seat 7 only")["success"]
    assert jobs.get_job(job["id"])["provider"] == "claude-dtlx-7"


def test_a_colon_route_keeps_its_lane_without_a_lane_table(tmp_path, monkeypatch, registry):
    """The store's own parser knows a registered lane when lane-names.json does not."""
    import providers
    from hermes_cli import config

    known = providers.get_provider_profile
    lanes = {n: providers.ProviderProfile(name=n, base_url="http://127.0.0.1:9/v1")
             for n in ("claude-dtlx-7", "claude-btpr")}
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: lanes.get(n) or known(n))
    monkeypatch.setattr(lane_facts, "_lane_table", lambda: None)
    monkeypatch.setattr(jobs, "_require_known_job_route", lambda *a, **k: None)
    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"provider": "claude-alr"}})
    ct.set_current_agent_model(None, None)
    pin = {"action": "create", "model": {"model": f"claude-dtlx-7:{OPUS}"}}
    with jobs.use_cron_store(tmp_path / "cron"):
        assert "claude-dtlx-7" in _tool(**pin)["error"]
        assert _tool(**pin, pin_sub_reason="seat 7 only")["success"]
        assert _tool(action="create", model={"model": f"claude-btpr:{OPUS}"})["success"]
        assert [(j["provider"], j["model"]) for j in jobs.load_jobs()] == [
            ("claude-dtlx-7", OPUS), ("claude-btpr", OPUS)]


@pytest.mark.parametrize("sep", ["/", ":"])
def test_an_alias_in_front_of_the_model_is_refused_too(tmp_path, monkeypatch, registry, sep):
    """The store writes ``claude-bridge/<model>`` as claude-bpx-0; the name the caller wrote is judged first."""
    import providers

    known = providers.get_provider_profile
    seat = providers.ProviderProfile(name="claude-bpx-0", aliases=("claude-bridge",), base_url="http://127.0.0.1:9/v1")
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: seat if n in ("claude-bridge", "claude-bpx-0") else known(n))
    monkeypatch.setattr(jobs, "_require_known_job_route", lambda *a, **k: None)
    ct.set_current_agent_model(None, None)
    alias, real = (["--model", f"{name}{sep}{OPUS}"] for name in ("claude-bridge", "claude-bpx-0"))
    why = ["--pin-sub", "seat test"]
    with jobs.use_cron_store(tmp_path / "cron"):
        assert jobs._resolve_stored_model_pair(alias[1], None) == (OPUS, "claude-bpx-0")
        assert _cron_cli("create", "every 2h", "Check", *alias, *why) == 1
        assert jobs.load_jobs() == []
        assert _cron_cli("create", "every 2h", "Check", "--model", OPUS, "--provider", "claude-alr") == 0
        (job,) = jobs.load_jobs()
        assert _cron_cli("edit", job["id"], *alias, *why) == 1
        assert jobs.get_job(job["id"])["provider"] == "claude-alr"
        # The seat by its own name, with a reason, is what the refusal asks for.
        assert _cron_cli("edit", job["id"], *real, *why) == 0
        assert jobs.get_job(job["id"])["provider"] == "claude-bpx-0"
        assert _cron_cli("edit", job["id"], *alias, *why) == 1


def test_an_auto_job_made_on_a_pin_rides_its_pool(cron_store):
    """The person picked the seat for the chat, so the job is asked for nothing."""
    ct.set_current_agent_model("claude-alx-7", OPUS)
    assert _tool(action="create", model="auto")["success"]
    (job,) = jobs.load_jobs()
    assert job["provider"] == "claude-alr"
