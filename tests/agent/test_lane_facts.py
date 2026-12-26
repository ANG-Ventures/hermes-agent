"""The lane record (agent/lane_facts.py) and the frozen table of what today's name checks answer.

fixtures/lane_answers.json holds a trimmed copy of hermes-home's lane-names.json, 29 lane names (its ten
pools and 19 one-seat forms), the facts of each, and every check's answer per name. A slice that moves
a reader onto the record edits the answers it means to change, one by one, and says why in its PR.
"""
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent.relay_lanes as rl

_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "lane_answers.json").read_text(encoding="utf-8"))
_TABLE, _FACTS, _ANSWERS = _FIXTURE["table"], _FIXTURE["facts"], _FIXTURE["answers"]
_REGISTRY = {"subs": [{"key": "local"}, {"key": "sub-vps-7"}, {"key": "sub-vps-26", "seat_name": "s"}]}


class _Home:
    """A hermes home with the two files the parser reads, rewritten with a new mtime each time."""

    def __init__(self, root):
        self.table = root / "plugins" / "model-providers" / "lane-names.json"
        self.registry = root / "usage-registry.json"
        hosts = root / "fleet" / "hosts.json"   # where today's pin_seat finds a seat
        self.table.parent.mkdir(parents=True)
        hosts.parent.mkdir()
        hosts.write_text(json.dumps({"hosts": [
            {"alias": alias, "services": {"a": f"claude-apx-{n}.service", "b": f"claude-bpx-{n}.service"}}
            for alias, n in (("local", 0), ("sub-vps-7", 7))]}), encoding="utf-8")
        self._tick = 1_000_000_000

    def write(self, path, text):
        path.write_text(text, encoding="utf-8")
        self._tick += 1
        os.utime(path, (self._tick, self._tick))

    def write_table(self, **changes):
        self.write(self.table, json.dumps({**_TABLE, **changes}))


@pytest.fixture
def home(tmp_path, monkeypatch):
    out = _Home(tmp_path)
    out.write_table()
    out.write(out.registry, json.dumps(_REGISTRY))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_USAGE_REGISTRY", str(out.registry))
    rl._TABLE_MEMO.clear()
    yield out
    rl._TABLE_MEMO.clear()


@pytest.fixture
def lf(home, monkeypatch):
    import agent.lane_facts as module

    for name, empty in (("_published", {}), ("_published_aliases", {}), ("_warned", set()), ("_grammar", None),
                        ("_table_read", None), ("_seats", None), ("_seats_stamp", None)):
        monkeypatch.setattr(module, name, empty)
    return module


def _row(facts):
    return {k: getattr(facts, k) for k in
            ("name", "family", "face", "host", "mode", "harness", "seat", "pool", "billing")}


# ── the record ────────────────────────────────────────────────────────────


def test_the_names_are_the_ten_pools_and_19_pins():
    pools = {n for n, f in _FACTS.items() if f["face"] == "pool"}
    assert pools == {row["name"] for row in _TABLE["pools"]}
    assert (len(pools), len(_FACTS)) == (10, 29)


@pytest.mark.parametrize("name", _FACTS)
def test_unpublished_lane_is_read_from_its_name(lf, name):
    facts = lf.lane_of(name)
    assert _row(facts) == _FACTS[name]
    assert facts.capabilities == frozenset()


@pytest.mark.parametrize("alias,name", [
    ("claude-api-proxy", "claude-apx-0"), ("claude-bridge-f3", "claude-bpx-3"), ("claude-bpp", "claude-bpr"),
    ("claude-bpr-tui", "claude-btpr"), ("claude-dtlrs", "claude-dtlr"), ("claude-bspx-s", "claude-bpx-26"),
    (" Claude-ALR ", "claude-alr"),
])
def test_other_spellings_give_the_canonical_lane(lf, alias, name):
    assert lf.lane_of(alias).name == name


@pytest.mark.parametrize("name", [
    None, "", "openrouter", "anthropic", "claude-duet", "claude-apx", "claude-apr-2", "claude-apr-s", "claude-apx-07",
    "claude-atpx-3", "claude-dalrs", "claude-bridge-f0", "claude-alx-q", "claude-apx-cli",
])
def test_not_a_lane(lf, name):
    assert lf.lane_of(name) is None


def test_a_pool_rows_capabilities_reach_its_unpublished_lanes(lf, home):
    home.write_table(pools=[
        {**row, "capabilities": ["eligibility", "from_a_newer_table"]} if row["name"] == "claude-alr" else row
        for row in _TABLE["pools"]])
    assert lf.lane_of("claude-alr").capabilities == {"eligibility"}
    assert lf.lane_of("claude-alx-7").capabilities == {"eligibility"}
    assert lf.lane_of("claude-alrf").capabilities == frozenset()


def test_published_facts_win_and_the_same_name_replaces(lf):
    parsed = lf.lane_of("claude-alx-26")
    published = lf.LaneFacts(**{**vars(parsed), "capabilities": frozenset({"lane_header"})})
    before = lf.generation()
    lf.register(published, aliases=("claude-old",))
    assert lf.generation() == before + 1
    for spelling in ("claude-alx-26", "claude-alx-s", "claude-alxs-26", "claude-old"):
        assert lf.lane_of(spelling) is published
    lf.register(published, aliases=("claude-old",))
    assert lf.generation() == before + 1
    lf.register(parsed)
    assert lf.lane_of("claude-alx-26") is parsed
    assert lf.lane_of("claude-old") is None


@pytest.mark.parametrize("broken", ["{", "[]", '{"prefix": "claude-"}', None])
def test_unreadable_table_keeps_the_last_good_facts(lf, home, caplog, broken):
    good, generation = lf.lane_of("claude-elr"), lf.generation()
    if broken is None:
        home.table.unlink()
    else:
        home.write(home.table, broken)
    with caplog.at_level(logging.WARNING, logger=lf.__name__):
        assert lf.lane_of("claude-elr") == good
        assert lf.lane_of("claude-alx-7").seat == "sub-vps-7"   # asked for the first time
        assert lf.generation() == generation
    assert len(caplog.records) == 1
    home.write_table(aliases=[{"old": "claude-new-alias", "new": "claude-elr"}])
    assert lf.lane_of("claude-new-alias") == good
    assert lf.generation() == generation + 1


def test_a_table_that_was_never_readable_gives_none_and_one_warning(lf, home, caplog):
    home.table.unlink()
    with caplog.at_level(logging.WARNING, logger=lf.__name__):
        assert lf.lane_of("claude-alr") is None
        assert lf.lane_of("claude-elr") is None
    assert len(caplog.records) == 1


def test_seat_names_follow_the_registry_and_survive_its_loss(lf, home, caplog):
    assert lf.lane_of("claude-alx-s").seat == "sub-vps-26"
    generation = lf.generation()
    home.write(home.registry, "{")
    with caplog.at_level(logging.WARNING, logger=lf.__name__):
        assert lf.lane_of("claude-alx-s").seat == "sub-vps-26"
        assert lf.lane_of("claude-alx-s").seat == "sub-vps-26"
    assert len(caplog.records) == 1
    home.write(home.registry, json.dumps({"subs": [{"key": "sub-vps-7", "seat_name": "s"}]}))
    assert lf.lane_of("claude-alx-s").seat == "sub-vps-7"
    assert lf.generation() == generation + 1
    # Two seats with one name: neither is meant.
    home.write(home.registry, json.dumps({"subs": [{"key": "sub-vps-7", "seat_name": "s"},
                                                   {"key": "sub-vps-26", "seat_name": "s"}]}))
    assert lf.lane_of("claude-alx-s") is None


# ── today's answers ───────────────────────────────────────────────────────

# Where each lane's registry entry dials. Pools dial their relay; a pin dials its relay or its seat's own box.
_RELAY = {row["name"]: row["relay"] + row["path"] for row in _TABLE["pools"]}
_BOX = "http://10.0.0.{n}:{port}"
_DIALS = {
    **_RELAY,
    "claude-apx-0": "http://127.0.0.1:18801/anthropic",
    "claude-apx-7": _BOX.format(n=7, port=18801) + "/anthropic",
    "claude-apx-26": _BOX.format(n=26, port=18801) + "/anthropic",
    "claude-alx-7": _RELAY["claude-alr"],
    "claude-alx-26": _BOX.format(n=26, port=18801) + "/anthropic",   # a seat outside the pool: its own box
    "claude-alxf-7": _RELAY["claude-alrf"],
    "claude-bpx-0": "http://127.0.0.1:18802/v1",
    "claude-bpx-7": _BOX.format(n=7, port=18802) + "/v1",
    "claude-btpx-7": _BOX.format(n=7, port=18802) + "/v1",
    "claude-dtlx-7": _RELAY["claude-dtlr"],
    "claude-dslx-7": _RELAY["claude-dtlr"],
    "claude-dtlxf-7": _RELAY["claude-dtlrf"],
    "claude-elx-0": "http://127.0.0.1:18821/pin/local/anthropic",
    "claude-elx-7": "http://127.0.0.1:18821/pin/sub-vps-7/anthropic",
    "claude-epx-7": "http://127.0.0.1:18821/pin/sub-vps-7/anthropic",
}


def _agent(name, **extra):
    """An agent on lane ``name``, as its primary, dialing what the registry says."""
    url = _DIALS.get(name, "")
    wire = "anthropic_messages" if url.endswith("/anthropic") else "chat_completions"
    return SimpleNamespace(provider=name, model="claude-opus-5-5", base_url=url, api_mode=wire, session_id="sid",
                           platform="cli", _primary_runtime={"provider": name, "model": "claude-opus-5-5",
                                                             "base_url": url}, **extra)


def _headers_sent(name):
    from agent.fork_ext import relay_headers as rh

    agent, kwargs = _agent(name), {}
    kwargs["extra_headers"] = dict(rh._pool_affinity_headers(agent))
    rh.merge_pool_capability_headers(agent, kwargs)
    rh.stamp_call_id(agent, kwargs)
    rh.stamp_correlation_headers(agent, kwargs)
    rh.stamp_bridge_lane(agent, kwargs)
    return sorted(kwargs["extra_headers"])


def _first_request_pin(name):
    from agent.fork_ext import relay_headers as rh

    agent = _agent(name, _first_request_extra_headers={rh.POOL_PIN_SUB_HEADER: "sub-vps-7"})
    return [sorted(rh.consume_first_request_headers(agent)), agent._fork_pin_sent]


def _aux_route_offered(name):
    from agent.fork_ext import relay_headers as rh

    return bool(rh._AUX_ROUTE_PROVIDER_RE.fullmatch(name) or rh.direct_pinned_face(name, _DIALS.get(name)))


def _eligibility_session_key(name):
    """How the ``/eligibility`` call names the session, or None when the lane makes none."""
    from agent import fallback_policy as fp
    from agent import fallback_wiring as fw

    seen = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fp, "fetch_eligibility", lambda *a, **kw: seen.append(next(k for k in kw if k != "model")))
        ask = fw._eligibility_fn(_agent(name))
        if ask is not None:
            ask()
    return seen[0] if seen else None


def _quota_seat_on_relay(name):
    from agent import fallback_events as fe

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fe, "pending_trigger_class", lambda agent: "quota_seat")
        return fe.quota_seat_on_relay(_agent(name))


def _conn_failure_unproven(name):
    from agent import fallback_policy as fp

    return fp.relay_conn_without_evidence(
        {"trigger_class": "conn", "from_provider": name, "err_head": "Connection error."})


def _served_by(name, seat):
    from agent import chat_completion_helpers as cch

    return list(cch._route_identity(name, {"x-pool-served-by": seat}, base_url=_DIALS.get(name)))


def _default_cron_chain(name):
    from cron import jobs

    job = {"provider": name, "model": "claude-opus-5-5", "prompt": "x"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("hermes_cli.model_registry.resolve", lambda *a, **kw: SimpleNamespace(ok=True))
        jobs._apply_a_lane_default_fallback(job)
    return [rung["provider"] for rung in job.get("fallback", ())]


def _checks():
    from agent import chat_completion_helpers as cch
    from agent import fallback_policy as fp
    from agent import request_body_budget as rbb
    from agent import usage_pricing as up
    from agent.fork_ext import relay_headers as rh
    from hermes_cli import model_policy as mp
    from hermes_cli import model_switch as ms
    from tools import cronjob_tools as ct

    return {
        "relay_lanes.is_relay_pooled": rl.is_relay_pooled,
        "relay_lanes.is_relay_pinned": rl.is_relay_pinned,
        "relay_lanes.is_relay_backed": rl.is_relay_backed,
        "relay_lanes.box_pin": rl.box_pin,
        "relay_lanes.SEAT_PIN_RE": lambda n: bool(rl.SEAT_PIN_RE.fullmatch(n)),
        "relay_lanes.is_subscription_lane": rl.is_subscription_lane,
        "fallback_policy.RELAY_PROVIDERS": lambda n: n in fp.RELAY_PROVIDERS,
        "fallback_policy.has_seat_signal": fp.has_seat_signal,
        "fallback_policy.pin_seat": fp.pin_seat,
        "fallback_policy.pin_hop": lambda n: fp.pin_hop(n, http_status=429),
        "fallback_policy.capacity_pin_on_relay": lambda n: fp.capacity_pin_on_relay(n, _DIALS.get(n)),
        "fallback_policy.skips_legacy_arm": lambda n: fp.skips_legacy_arm("quota_model", n),
        "fallback_policy.plain_provider": lambda n: fp._plain_provider({"from_provider": n}),
        "fallback_policy.relay_conn_without_evidence": _conn_failure_unproven,
        "fallback_events.quota_seat_on_relay": _quota_seat_on_relay,
        "fallback_wiring.eligibility_session_key": _eligibility_session_key,
        "chat_completion_helpers.POOLED_PROVIDERS": lambda n: n in cch._POOLED_PROVIDERS,
        "chat_completion_helpers.served_by_seat": lambda n: _served_by(n, "sub-vps-7"),
        "chat_completion_helpers.served_by_credit_key": lambda n: _served_by(n, "credit:sub-vps-7"),
        "relay_headers.headers_sent": _headers_sent,
        "relay_headers.first_request_pin": _first_request_pin,
        "relay_headers.fork_seat_lane": rh.fork_seat_lane,
        "relay_headers.pooled_capability_face": rh.pooled_capability_face,
        "relay_headers.pool_capability_lane": rh.pool_capability_lane,
        "relay_headers.direct_pinned_face": lambda n: rh.direct_pinned_face(n, _DIALS.get(n)),
        "relay_headers.aux_route_offered": _aux_route_offered,
        "relay_headers.receipt_relay_class": lambda n: rh.receipt_relay_class(n, _DIALS.get(n)),
        "request_body_budget.CLAUDE_ANTHROPIC_RELAY_RE":
            lambda n: bool(rbb._CLAUDE_ANTHROPIC_RELAY_RE.fullmatch(n)),
        "usage_pricing.is_notional_anthropic_provider": up.is_notional_anthropic_provider,
        "usage_pricing.custom_lane": lambda n: up._resolve_notional_custom_lane(f"custom:{n}"),
        "model_policy.is_sub_pin_route": lambda n: mp.is_sub_pin_route(None, n),
        "model_policy.sub_pin_family_pool": mp.sub_pin_family_pool,
        "model_policy.pin_needs_reason": lambda n: mp.pinned_sub_provider_error(None, n) is not None,
        "model_policy.personal_seat": lambda n: mp.personal_seat_pin_reason_error(None, n, "x") is not None,
        "model_policy.PRE_RENAME_PROVIDER_ALIAS_RE": lambda n: bool(mp.PRE_RENAME_PROVIDER_ALIAS_RE.match(n)),
        "model_switch.picker_hidden": lambda n: bool(ms._PICKER_HIDDEN_FAILOVER_LANE_RE.match(n)),
        "cronjob_tools.pool_for_single_sub": ct._pool_for_single_sub,
        "cron.jobs.default_fallback_chain": _default_cron_chain,
    }


@pytest.fixture
def registry(home, monkeypatch):
    from agent.fork_ext import relay_headers as rh

    monkeypatch.setattr(rh, "_provider_base_url", _DIALS.get)
    monkeypatch.setattr(rh, "_profile_origin", lambda name: "")
    monkeypatch.setattr(rh, "_bridge_lane_enabled", lambda: True)
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def test_every_check_answers_as_frozen(registry):
    """Each differing cell is one answer some route, header, price or picker now gets differently."""
    got = json.loads(json.dumps({check: {n: ask(n) for n in _FACTS} for check, ask in _checks().items()}))
    assert set(got) == set(_ANSWERS)
    changed = {f"{check} [{n}]": (_ANSWERS[check][n], now)
               for check, row in got.items() for n, now in row.items() if _ANSWERS[check][n] != now}
    assert changed == {}
