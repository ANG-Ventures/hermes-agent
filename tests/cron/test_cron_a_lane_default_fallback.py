"""cron create on an A-lane pin gets the ruling's chain (t_6c0138c7).

Ace 2026-10-02/10-20: an A-lane falls back to the D-lane (dtlr) first, then a B-lane (btpr).
A session-minted one-shot pinned to claude-alr with no ``fallback`` was pin-filtered by the
scheduler to alr->alr and paged lane-fallback-census every time.
"""
from types import SimpleNamespace

import pytest

from cron import jobs
from cron.scheduler import _resolve_job_fallback_chain
from hermes_cli.config import load_config_readonly
from hermes_constants import get_hermes_home

pytestmark = pytest.mark.usefixtures("lane_names")

MODEL = "claude-fable-5-1"
GLOBAL = [{"provider": "claude-alr", "model": MODEL}, {"provider": "claude-dtlr", "model": MODEL}]


@pytest.fixture
def served(monkeypatch):
    """Every lane serves every model unless listed in ``refuse``; no live catalog reads."""
    refuse = set()

    def fake_resolve(provider, model, **_kw):
        return SimpleNamespace(ok=(provider, model) not in refuse)

    monkeypatch.setattr("hermes_cli.model_registry.resolve", fake_resolve)
    monkeypatch.setattr(jobs, "_require_known_job_route", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_resolve_stored_model_pair", lambda m, p: (m, p))
    monkeypatch.setattr("hermes_cli.model_policy.validate_worker_model", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.model_policy.sub_pin_admission_error", lambda name: None)
    return refuse


def _create(tmp_path, **kw):
    with jobs.use_cron_store(tmp_path / "cron"):
        job = jobs.create_job(prompt="approve #6194", schedule="every 10m", **kw)
        return next(j for j in jobs.load_jobs() if j["id"] == job["id"])


@pytest.mark.parametrize("lane", ["claude-alr", "claude-apr", "claude-alrf", "claude-alx-3"])
def test_a_lane_pin_gets_dtlr_then_btpr(tmp_path, served, lane):
    job = _create(tmp_path, model=MODEL, provider=lane, pin_sub_reason="seat test")
    assert job["fallback"] == [{"provider": "claude-dtlr", "model": MODEL},
                               {"provider": "claude-btpr", "model": MODEL}]
    assert job["allow_cross_provider_fallback"] is True
    # What the scheduler will actually walk: the ruling chain, not alr->alr.
    assert [e["provider"] for e in _resolve_job_fallback_chain(job, GLOBAL, job["id"])] == [
        "claude-dtlr", "claude-btpr"]


@pytest.mark.parametrize("lane", ["claude-dtlr", "claude-btpr", "claude-bpr", "claude-clr", "openai-codex"])
def test_non_a_lane_untouched(tmp_path, served, lane):
    job = _create(tmp_path, model=MODEL, provider=lane)
    assert "fallback" not in job and "allow_cross_provider_fallback" not in job


@pytest.mark.parametrize("lane", ["claude-alr", "claude-apr", "claude-alrf"])
def test_a_lane_gets_the_chain_without_a_lane_table(tmp_path, served, monkeypatch, lane):
    """The spelling names the family where no lane-names.json can, as it does for the pin guard."""
    monkeypatch.setattr("agent.lane_facts._lane_table", lambda: None)
    job = _create(tmp_path, model=MODEL, provider=lane)
    assert [e["provider"] for e in job["fallback"]] == ["claude-dtlr", "claude-btpr"]
    assert "fallback" not in _create(tmp_path, model=MODEL, provider="claude-bpr")


@pytest.mark.parametrize("bare, pool", [("claude-apx", "claude-apr"), ("claude-bpx", "claude-bpr")])
def test_a_pin_name_without_its_seat_is_no_lane(tmp_path, served, bare, pool):
    """No provider is called ``claude-apx``, so every run of the job would fail; a reason changes nothing."""
    for reason in (None, "why"):
        with pytest.raises(ValueError, match=f"'{bare}' names no lane.*pool provider {pool} "):
            _create(tmp_path, model=MODEL, provider=bare, pin_sub_reason=reason)
    job = _create(tmp_path, model=MODEL, provider=pool)
    with jobs.use_cron_store(tmp_path / "cron"), pytest.raises(ValueError, match="names no lane"):
        jobs.update_job(job["id"], {"provider": bare})


def test_a_home_that_defines_the_bare_name_keeps_it(tmp_path, served):
    (get_hermes_home() / "config.yaml").write_text(
        "providers:\n" + "".join(f"  {n}: {{base_url: 'http://127.0.0.1:9/v1', api_key: t}}\n"
                                 for n in ("claude-apx", "claude-bpx")), encoding="utf-8")
    job = _create(tmp_path, model=MODEL, provider="claude-apx")
    assert [e["provider"] for e in job["fallback"]] == ["claude-dtlr", "claude-btpr"]
    assert "fallback" not in _create(tmp_path, model=MODEL, provider="claude-bpx")


def test_unserved_rung_dropped(tmp_path, served):
    served.add(("claude-btpr", MODEL))
    job = _create(tmp_path, model=MODEL, provider="claude-alr")
    assert job["fallback"] == [{"provider": "claude-dtlr", "model": MODEL}]


def test_existing_job_fallback_respected(served):
    job = {"provider": "claude-alr", "model": MODEL, "fallback": [{"provider": "claude-clr", "model": MODEL}]}
    jobs._apply_a_lane_default_fallback(job)
    assert job["fallback"] == [{"provider": "claude-clr", "model": MODEL}]
    assert "allow_cross_provider_fallback" not in job
    opted_out = {"provider": "claude-alr", "model": MODEL, "allow_cross_provider_fallback": False}
    jobs._apply_a_lane_default_fallback(opted_out)
    assert "fallback" not in opted_out


def _configure(value):
    (get_hermes_home() / "config.yaml").write_text(f"cron:\n  a_lane_fallback_providers: {value}\n", encoding="utf-8")


@pytest.mark.parametrize("value, lanes", [("[claude-elr]", ["claude-elr"]), ("[]", []), ("", [])])
def test_configured_lanes_replace_the_default(tmp_path, served, value, lanes):
    """t_15537f82: a client install names its own lanes, or none; our relay is never added."""
    _configure(value)
    job = _create(tmp_path, model=MODEL, provider="claude-alr")
    assert job.get("fallback", []) == [{"provider": lane, "model": MODEL} for lane in lanes]
    # With no lanes the scheduler keeps the job on its own lane, whatever the global chain holds.
    walked = _resolve_job_fallback_chain(job, GLOBAL, job["id"])
    assert [e["provider"] for e in walked] == (lanes or ["claude-alr"])


@pytest.mark.parametrize("value", ["claude-elr", "[{provider: claude-elr}]", "['']", "[Auto]"])
def test_malformed_lanes_refuse_the_create(tmp_path, served, value):
    """A typo must not bring the default relay back."""
    _configure(value)
    with pytest.raises(ValueError, match="cron.a_lane_fallback_providers"):
        _create(tmp_path, model=MODEL, provider="claude-alr")


@pytest.mark.parametrize("read_before", [False, True])
def test_unreadable_config_refuses_the_create(tmp_path, served, read_before):
    """Broken YAML recovers to the built-in defaults elsewhere; here that would store our relay."""
    _configure("[claude-elr")
    if read_before:  # a recovered read is cached, and must not satisfy the strict one
        load_config_readonly()
    with pytest.raises(ValueError, match="cron.a_lane_fallback_providers"):
        _create(tmp_path, model=MODEL, provider="claude-alr")
    with jobs.use_cron_store(tmp_path / "cron"):
        assert jobs.load_jobs() == []
