"""A provider's ``api_key_env_vars`` are in priority order, and its pool keeps that order.

A row is seeded the first time its variable is seen, so a home that held only the provider's
shared fallback key got that row at priority 0. When the provider's own key reached ``.env``
later, its row was appended behind the fallback and ``fill_first`` kept sending the fallback.
"""

from __future__ import annotations

import json

import pytest

OWN_VAR, SHARED_VAR = "SYNLANE_OWN_KEY", "SYNLANE_SHARED_KEY"
OWN_KEY = "syn-own-" + "a" * 24
SHARED_KEY = "syn-shared-" + "b" * 24
PROVIDER = "synlane"


def _env_row(cid: str, var: str, priority: int) -> dict:
    return {"id": cid, "label": var, "auth_type": "api_key", "priority": priority, "source": f"env:{var}"}


def _write(home, *, env: dict, rows: list[dict], strategy: str = "") -> None:
    (home / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    (home / "config.yaml").write_text(
        f"credential_pool_strategies:\n  {PROVIDER}: {strategy}\n" if strategy else "", encoding="utf-8")
    (home / "auth.json").write_text(
        json.dumps({"version": 1, "credential_pool": {PROVIDER: rows}}), encoding="utf-8")
    from hermes_cli.config import invalidate_env_cache
    invalidate_env_cache()


def _disk_sources(home) -> list[str]:
    rows = json.loads((home / "auth.json").read_text(encoding="utf-8"))["credential_pool"][PROVIDER]
    return [row["source"] for row in sorted(rows, key=lambda row: row["priority"])]


@pytest.fixture
def home(tmp_path, monkeypatch):
    from hermes_cli import provider_seam
    from hermes_cli.auth import PROVIDER_REGISTRY, ProviderConfig

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in (OWN_VAR, SHARED_VAR):
        monkeypatch.delenv(var, raising=False)
    generation = provider_seam.snapshot()  # the registries are additive: the whole generation goes back
    PROVIDER_REGISTRY[PROVIDER] = ProviderConfig(  # as a provider plugin registers a lane with a fallback key
        id=PROVIDER, name="Synthetic lane", auth_type="api_key",
        inference_base_url="http://127.0.0.1:9/v1", api_key_env_vars=(OWN_VAR, SHARED_VAR))
    yield home
    provider_seam._restore(generation)


def test_own_key_added_after_the_fallback_row_is_picked_first(home):
    from agent.credential_pool import load_pool

    _write(home, env={SHARED_VAR: SHARED_KEY, OWN_VAR: OWN_KEY}, rows=[_env_row("sh1", SHARED_VAR, 0)])

    assert load_pool(PROVIDER).select().runtime_api_key == OWN_KEY
    assert _disk_sources(home) == [f"env:{OWN_VAR}", f"env:{SHARED_VAR}"]
    assert load_pool(PROVIDER).select().runtime_api_key == OWN_KEY  # and it holds on the next start


def test_home_that_already_seeded_both_rows_in_the_old_order_is_healed(home):
    from agent.credential_pool import load_pool

    _write(home, env={SHARED_VAR: SHARED_KEY, OWN_VAR: OWN_KEY},
           rows=[_env_row("sh1", SHARED_VAR, 0), _env_row("ow1", OWN_VAR, 1)])

    assert load_pool(PROVIDER).select().runtime_api_key == OWN_KEY
    assert _disk_sources(home) == [f"env:{OWN_VAR}", f"env:{SHARED_VAR}"]


def test_fallback_still_serves_a_home_without_the_own_key(home):
    from agent.credential_pool import load_pool

    _write(home, env={SHARED_VAR: SHARED_KEY}, rows=[_env_row("sh1", SHARED_VAR, 0)])

    assert load_pool(PROVIDER).select().runtime_api_key == SHARED_KEY


def test_manual_rows_keep_their_places_around_the_env_rows(home):
    from agent.credential_pool import load_pool

    manual = {"id": "man", "label": "mine", "auth_type": "api_key", "priority": 0, "source": "manual",
              "access_token": "syn-manual-" + "c" * 24}
    _write(home, env={SHARED_VAR: SHARED_KEY, OWN_VAR: OWN_KEY},
           rows=[manual, _env_row("sh1", SHARED_VAR, 1), _env_row("ow1", OWN_VAR, 2)])

    load_pool(PROVIDER)
    assert _disk_sources(home) == ["manual", f"env:{OWN_VAR}", f"env:{SHARED_VAR}"]


def test_round_robin_rotation_is_left_alone(home):
    from agent.credential_pool import load_pool

    _write(home, env={SHARED_VAR: SHARED_KEY, OWN_VAR: OWN_KEY}, strategy="round_robin",
           rows=[_env_row("sh1", SHARED_VAR, 0), _env_row("ow1", OWN_VAR, 1)])

    assert {load_pool(PROVIDER).select().runtime_api_key for _ in range(2)} == {OWN_KEY, SHARED_KEY}


def test_first_seed_of_the_own_key_leaves_the_fallback_behind_a_manual_row(home):
    from agent.credential_pool import load_pool

    manual = {"id": "man", "label": "mine", "auth_type": "api_key", "priority": 1, "source": "manual",
              "access_token": "syn-manual-" + "c" * 24}
    _write(home, env={SHARED_VAR: SHARED_KEY, OWN_VAR: OWN_KEY}, rows=[_env_row("sh1", SHARED_VAR, 0), manual])

    load_pool(PROVIDER)
    assert _disk_sources(home) == [f"env:{OWN_VAR}", "manual", f"env:{SHARED_VAR}"]
    load_pool(PROVIDER)
    assert _disk_sources(home) == [f"env:{OWN_VAR}", "manual", f"env:{SHARED_VAR}"]
