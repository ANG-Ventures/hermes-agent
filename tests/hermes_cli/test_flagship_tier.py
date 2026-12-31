"""A registry row's ``tier: flagship`` bans an id for workers and crons even when its name has none of the
three flagship words (ontology A1 M2, t_e2ff2e1c). The word test stays; the tier only adds matches."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cron.fork_ext.fable_refusal import CronFlagshipRefused, admit
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import model_policy as mp

NEW = "gpt-9-nova"
#: A built-in id: its row is never read for price or window, but its tier must count.
BUILTIN = "claude-opus-5-5"


@pytest.fixture
def home(tmp_path, monkeypatch, proven_operator):
    root = tmp_path / ".hermes"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _rows(root, {NEW: {"tier": "flagship"}, "claude-nova-9-1": {"tier": "flagship"},
                 "gpt-9-sol": {"context": 1000}, "gpt-9-astra": {"context": 1000}})
    (root / "config" / "model-slots.json").write_text(json.dumps({"slots": {"nova": NEW, "sol": "gpt-9-sol"}}))
    return root


def _rows(root, rows):
    (root / "config" / "model-meta.json").write_text(json.dumps({"models": rows}), encoding="utf-8")


@pytest.mark.parametrize("model", [
    NEW, "GPT-9-Nova", f"cpa/{NEW}", f"openrouter/openai/{NEW}", "nova", "cpa/nova", f"{NEW}-900k",
    "claude-nova-9.1", "claude-nova-9-1-20270101",
    f"openai-codex:{NEW}", f"openai-codex:{NEW}-900k", "anthropic:claude-nova-9.1", f"openai/{NEW}:free",
])
def test_tier_row_matches_every_spelling(home, model):
    assert mp.flagship_model_match(model, {}) == "tier: flagship"
    with pytest.raises(ValueError, match="orchestrator-only"):
        mp.validate_worker_model(model, config={})


@pytest.mark.parametrize("key, model", [
    (f"{NEW}:free", f"custom:openai/{NEW}:free"), (f"{NEW}:free", f"openrouter/openai/{NEW}:free"),
    (f"{NEW}:free", f"custom:{NEW}:free"), (f"openai/{NEW}", f"custom:openai/{NEW}:free"),
    (f"openai/{NEW}", f"openrouter/openai/{NEW}-900k"),
])
def test_tagged_or_vendor_row_key_is_found_behind_a_route_prefix(home, key, model):
    _rows(home, {key: {"tier": "flagship"}})
    with pytest.raises(CronFlagshipRefused):
        admit("j", model, None)
    assert mp.flagship_model_match(NEW, {}) == "tier: flagship"  # a tag is a price plan, not another model


@pytest.mark.parametrize("key, model, provider", [
    ("z-ai/glm-5.3", "glm-5.3", "nvidia"),  # agent_init restores the vendor from the static catalog
    ("nvidia/nemotron-3-ultra-550b-a55b", "nemotron-3-ultra-550b-a55b", "nvidia"),
    (f"openai/{NEW}", "nova", "openrouter"),  # a slot's id gets the vendor prefix
])
def test_the_id_a_provider_turns_the_name_into_is_checked(home, key, model, provider):
    _rows(home, {key: {"tier": "flagship"}})
    with pytest.raises(CronFlagshipRefused):
        admit("j", model, None)  # no provider in hand: any provider's spelling counts
    with pytest.raises(ValueError, match="orchestrator-only"):
        mp.validate_worker_model(f"{provider}/{model}", config={})
    assert mp.flagship_model_match(model, {}, provider) == "tier: flagship"
    assert mp.flagship_model_match(model, {}, "custom") is None  # custom sends the name as given


@pytest.mark.parametrize("key", [
    "anthropic/claude-nova-9-1:free", "anthropic/claude-nova-9-1", "anthropic/claude-nova-9.1:free"])
@pytest.mark.parametrize("model", [
    "anthropic/claude-nova-9-1:free", "anthropic/claude-nova-9.1:free", "anthropic/claude-nova-9-1-20270101:free",
    "custom:anthropic/claude-nova-9-1-20270101:free", "openrouter/anthropic/claude-nova-9.1-20270101:free",
    "claude-nova-9-1", "claude-nova-9.1", "claude-nova-9-1-20261227", "anthropic/claude-nova-9.1",
    "claude-nova-9.1:beta",
])
def test_vendor_and_tag_row_covers_every_spelling_tagged_or_not(home, key, model):
    _rows(home, {key: {"tier": "flagship"}, "claude-nova-9-1": {"tier": "standard"}})
    with pytest.raises(CronFlagshipRefused):
        admit("j", model, None)
    with pytest.raises(ValueError, match="orchestrator-only"):
        mp.validate_worker_model(model, config={})
    for other in (f"{NEW}:free", "claude-nova-9-2:free", "claude-nova-9-2", "free"):
        assert mp.flagship_model_match(other, {}) is None


@pytest.mark.parametrize("key, model", [
    ("free", f"{NEW}:free"), ("free", f"custom:{NEW}:free"), ("free", f"openrouter/openai/{NEW}:free"),
    (NEW, f"custom:qwen3:{NEW}"), (NEW, f"other:{NEW}"),
])
def test_a_tag_is_never_read_as_a_model_id(home, key, model):
    _rows(home, {key: {"tier": "flagship"}})
    assert mp.flagship_model_match(model, {}) is None
    assert mp.flagship_model_match(key, {}) == "tier: flagship"


def test_worker_dispatch_refuses_a_tier_flagship_until_overridden(home, all_assignees_spawnable):
    kb.init_db()
    spawned = []
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="orchestrator-only"):
            kb.create_task(conn, title="pinned", assignee="worker", model_override=NEW)
        task_id = kb.create_task(conn, title="row written by hand", assignee="worker")
        conn.execute("UPDATE tasks SET model_override = ? WHERE id = ?", (NEW, task_id))
        conn.commit()
        refused = kbd.dispatch_once(conn, spawn_fn=lambda task, ws: spawned.append(task.id))
        assert (refused.flagship_refused, spawned) == ([task_id], [])
        kb.add_comment(conn, task_id, "apollo", "flagship override: approved")
        kbd.dispatch_once(conn, spawn_fn=lambda task, ws: spawned.append(task.id))
    assert spawned == [task_id]


def test_cron_run_refuses_a_tier_flagship(home):
    sol = {"provider": "cpa", "model": "gpt-9-sol"}
    with pytest.raises(CronFlagshipRefused):
        admit("j", NEW, None)
    with pytest.raises(CronFlagshipRefused):
        admit("j", f"openai-codex:{NEW}", None)  # the agent strips the prefix after this check
    route = admit("j", "gpt-9-sol", [{"provider": "cpa", "model": NEW}, sol])
    assert (route.chain, route.refused) == ([sol], [f"cpa/{NEW}"])


def test_word_test_stays_without_a_row_or_a_tier(home):
    assert mp.flagship_model_match("claude-fable-9", {}) == "fable"  # no row
    assert mp.flagship_model_match("gpt-9-astra", {}) == "astra"  # a row without a tier
    for ordinary in ("gpt-9-sol", "sol", "gpt-9-nova-mini", "no-such-model", "openai-codex:gpt-9-sol", "qwen3:8b"):
        assert mp.flagship_model_match(ordinary, {}) is None


def test_a_miss_spells_the_name_for_every_provider_only_once(home, monkeypatch):
    """The dispatcher asks for every candidate card of a tick; one miss is dozens of normalizations."""
    from hermes_cli import model_normalize

    real, calls = model_normalize.normalize_model_for_provider, []
    monkeypatch.setattr(model_normalize, "normalize_model_for_provider", lambda *a: calls.append(a) or real(*a))
    mp.flagship_model_match("gpt-9-sol", {})  # provider discovery is done after this
    calls.clear()
    assert mp.flagship_model_match("kimi-k9", {}) is None
    once = len(calls)
    for _ in range(99):
        assert mp.flagship_model_match("kimi-k9", {}) is None
    assert (once > 0, len(calls)) == (True, once)


@pytest.mark.parametrize("model", ["custom:kimi-k9", "custom:box:kimi-k9", "qwen3:8b", "late-provider:kimi-k9"])
def test_a_remembered_miss_with_a_colon_asks_neither_plugins_nor_config(home, monkeypatch, model):
    from hermes_cli import config, provider_seam

    asked = []
    monkeypatch.setattr(provider_seam, "_refresh_callbacks", [lambda *a: asked.append(a)])
    real = config._load_config_cache_sig
    monkeypatch.setattr(config, "_load_config_cache_sig", lambda *a, **k: asked.append(a) or real(*a, **k))
    assert mp.flagship_model_match(model, {}) is None
    asked.clear()
    assert mp.flagship_model_match(model, {}) is None
    assert asked == []


def test_a_plugin_that_publishes_the_prefix_later_brings_the_ban(home, monkeypatch):
    from hermes_cli import provider_seam

    before, ready = provider_seam.snapshot(), []
    monkeypatch.setattr(provider_seam, "_refresh_callbacks", [
        lambda reason, name: provider_seam.publish({"_KNOWN_PROVIDER_NAMES": [name]}) and None if ready else None])
    try:
        assert mp.flagship_model_match(f"late-lane:{NEW}", {}) is None
        ready.append(True)
        assert mp.flagship_model_match(f"late-lane:{NEW}", {}) == "tier: flagship"
    finally:
        provider_seam._restore(before)


def test_a_remembered_miss_ends_when_what_it_was_read_from_changes(home):
    from hermes_cli import provider_seam

    named, late = f"custom:box:{NEW}", f"late-provider:{NEW}"
    assert [mp.flagship_model_match(m, {}) for m in (named, late, "gpt-9-sol")] == [None] * 3
    (home / "config.yaml").write_text(json.dumps({"providers": {"box": {"base_url": "http://127.0.0.1:1/v1"}}}))
    assert mp.flagship_model_match(named, {}) == "tier: flagship"
    before = provider_seam.snapshot()
    try:
        provider_seam.publish({"_KNOWN_PROVIDER_NAMES": ["late-provider"]})
        assert mp.flagship_model_match(late, {}) == "tier: flagship"
    finally:
        provider_seam._restore(before)
    _rows(home, {"gpt-9-sol": {"tier": "flagship"}})
    assert mp.flagship_model_match("gpt-9-sol", {}) == "tier: flagship"
    assert mp.flagship_model_match("sol", {}) == "tier: flagship"


def test_builtin_id_reads_its_tier(home):
    from agent.model_identity import model_identity

    assert model_identity(BUILTIN).builtin
    assert mp.flagship_model_match(BUILTIN, {}) is None
    _rows(home, {BUILTIN: {"tier": "flagship"}})
    assert mp.flagship_model_match(BUILTIN, {}) == "tier: flagship"


@pytest.mark.parametrize("words", [["ultra-worker"], ["fable", "astra", "mythos"]])
def test_configured_list_is_the_whole_ban_for_workers_but_not_for_crons(home, words):
    (home / "config.yaml").write_text(json.dumps({"kanban": {"banned_worker_model_substrings": words}}))
    assert mp.flagship_model_match(NEW) is None
    assert mp.flagship_model_match(f"{words[0]}-1") == words[0]
    with pytest.raises(CronFlagshipRefused):
        admit("j", NEW, None)


@pytest.mark.parametrize("text", ["{torn", "[]", '{"models": {"gpt-9-nova": {"tier": 3}}}', None])
def test_view_never_read_well_leaves_the_word_test(home, text):
    path = home / "config" / "model-meta.json"
    path.unlink()
    if text is not None:
        path.write_text(text)
    assert mp.flagship_model_match(NEW, {}) is None
    assert mp.flagship_model_match("claude-fable-5-2", {}) == "fable"


def _refusals(model):
    """The gates that refuse ``model``. Every other gate asks ``flagship_model_match`` with one of these inputs."""
    def raises(error, call, *args, **kwargs):
        try:
            call(*args, **kwargs)
        except error:
            return True
        return False

    allowance = {"kanban": {"flagship_profile_allowances": {"w": "r"}}}
    return [
        bool(mp.flagship_model_match(model, {})),
        raises(ValueError, mp.validate_worker_model, model, config={}),
        bool(mp.assignee_route_gated(model, {})),
        raises(CronFlagshipRefused, admit, "j", model, None),
        bool(admit("j", "gpt-9-sol", [{"provider": "cpa", "model": model}]).refused),
        bool(mp.profile_flagship_allowance("w", model, allowance)),
        bool(mp.is_firepower_model(model, {})),
    ]


NOVA = ("claude-nova-9-1", "claude-nova-9.1", "anthropic/claude-nova-9-1", "anthropic/claude-nova-9.1",
        "anthropic:claude-nova-9-1", "openrouter/anthropic/claude-nova-9.1", "claude-nova-9-1-20261227")


@pytest.mark.parametrize("key", [
    "anthropic/claude-nova-9-1-20261227", "claude-nova-9.1-20261227", "anthropic/claude-nova-9-1-20261227:free",
    "anthropic:claude-nova-9-1:free", "anthropic:claude-nova-9-1", "openai:claude-nova-9-1",
    "unloaded-lane:claude-nova-9-1:free", "openrouter:anthropic/claude-nova-9-1:free",
    "openrouter/anthropic/claude-nova-9-1",
])
def test_a_dated_or_provider_prefixed_row_bans_the_model_and_no_other(home, key):
    _rows(home, {key: {"tier": "flagship"}})
    assert {model: _refusals(model) for model in NOVA} == {model: [True] * 7 for model in NOVA}
    for other in ("claude-nova-9-10", "claude-nova-9", "anthropic/claude-nova-9-10", "claude-nova-9-10-20261227",
                  "free", "20261227", "anthropic", "openai", "openrouter", "unloaded-lane"):
        assert mp.flagship_model_match(other, {}) is None, other


@pytest.mark.parametrize("key", [
    "{p}", "{p}:free", "{p}:gpt-9-nova", "{p}:gpt-9-nova:free", "{p}/gpt-9-nova", "openrouter/{p}", "custom:{p}",
    "openrouter:{p}:free", "custom:openrouter:{p}:free",
])
@pytest.mark.parametrize("provider", ["anthropic", "openai", "openai-codex", "openrouter", "custom", "z-ai"])
def test_no_row_key_bans_a_provider_name(home, key, provider):
    _rows(home, {key.format(p=provider): {"tier": "flagship"}})
    assert mp.flagship_model_match(provider, {}) is None


def test_an_unknown_tier_word_is_no_tier_and_is_logged_once(home, caplog):
    assert mp.flagship_model_match(NEW, {})
    for rows in ({NEW: {"tier": "flaghsip"}}, {"bogus": 42}, {"gpt-9-sol": {"context": 1000}}, {NEW: {"tier": "flaghsip"}}):
        _rows(home, rows)
        assert mp.flagship_model_match(NEW, {}) == "tier: flagship", rows
        assert mp.flagship_model_match("gpt-9-sol", {}) is None
    assert [r.getMessage().count(NEW) for r in caplog.records if "flaghsip" in r.getMessage()] == [1]


@pytest.mark.parametrize("old, new", [
    ("claude-nova-9.1", "claude-nova-9-1"), ("claude-nova-9-1", "anthropic/claude-nova-9.1"),
    ("claude-nova-9-1-20261227", "claude-nova-9-1"), ("anthropic:claude-nova-9-1:free", "claude-nova-9-1"),
])
def test_a_respelled_row_keeps_the_ban_until_it_says_another_tier(home, old, new):
    _rows(home, {old: {"tier": "flagship"}})
    assert mp.flagship_model_match("claude-nova-9-1", {})
    for row in ({"tier": 3}, {}, {"tier": "flaghsip"}):
        _rows(home, {new: row, "claude-nova-9-10": {"tier": "standard"}})
        assert mp.flagship_model_match("claude-nova-9-1", {}) == "tier: flagship", row
    _rows(home, {new: {"tier": "standard"}})
    assert mp.flagship_model_match("claude-nova-9-1", {}) is None


@pytest.mark.parametrize("old, new, lifted", [
    ("anthropic/claude-nova-9-1", "other/claude-nova-9-1", False), ("claude-nova-9-1", "other/claude-nova-9-1", False),
    ("openrouter/anthropic/claude-nova-9-1", "openrouter:anthropic/claude-nova-9.1", True),
    ("openrouter:anthropic/claude-nova-9-1", "openrouter/anthropic/claude-nova-9.1", True),
    ("openrouter/anthropic/claude-nova-9-1", "openrouter/other/claude-nova-9-1", False),
    ("anthropic/claude-nova-9-1", "claude-nova-9.1", True), ("claude-nova-9-1", "anthropic/claude-nova-9.1", True),
])
def test_only_a_row_of_the_same_vendor_lifts_a_kept_ban(home, old, new, lifted):
    for left in ({}, {old: {"context": 1000}}):  # the old row is gone, or there with no tier
        _rows(home, {old: {"tier": "flagship"}})
        assert mp.flagship_model_match(old, {})
        _rows(home, {new: {"tier": "standard"}, **left})
        assert (mp.flagship_model_match(old, {}) is None) is lifted, left


OLD_ROW, STANDARD_ALIAS = {"claude-nova-9-1": {"tier": "flagship"}}, {"anthropic/claude-nova-9.1": {"tier": "standard"}}


@pytest.mark.parametrize("before", [
    [OLD_ROW | STANDARD_ALIAS],                                    # the standard row stood there all along
    [OLD_ROW | STANDARD_ALIAS, OLD_ROW],                           # it was gone for one read
    [OLD_ROW | STANDARD_ALIAS, {}], [OLD_ROW | STANDARD_ALIAS, {"broken": 42}],
])
@pytest.mark.parametrize("left", [None, {"tier": "flaghsip"}, {"tier": None}])
def test_a_standard_row_lifts_the_ban_once_no_row_says_flagship(home, before, left):
    """Prism a29b66210996, with the operator's rule: whether the standard row is new in this read does not matter."""
    for rows in before:
        _rows(home, rows)
        assert mp.flagship_model_match("claude-nova-9-1", {}) == "tier: flagship", rows
    _rows(home, STANDARD_ALIAS | ({"claude-nova-9-1": left} if left else {}))
    assert mp.flagship_model_match("claude-nova-9-1", {}) is None


@pytest.mark.parametrize("keys", [("gpt-9-nova", " GPT-9-Nova"), ("GPT-9-Nova", "gpt-9-nova")])
@pytest.mark.parametrize("second", ["standard", "flaghsip"])
def test_flagship_wins_between_two_spellings_of_one_key(home, keys, second):
    """Prism 4e52cfb7d0a1: whichever of the two rows stands last."""
    for order in (keys, keys[::-1]):
        tiers = {keys[0]: {"tier": "flagship"}, keys[1]: {"tier": second}}
        _rows(home, {key: tiers[key] for key in order})
        assert mp.flagship_model_match("gpt-9-nova", {}) == "tier: flagship", order


def test_a_sent_ban_hides_no_facts_of_another_row(home):
    """Prism 814c4ad53568: here ``cpa/gpt-9-nova`` reads the context of the bare row once its own row is gone."""
    from hermes_cli import model_registry as mr

    _rows(home, {"cpa/gpt-9-nova": {"tier": "flagship"}})
    assert mp.flagship_model_match("cpa/gpt-9-nova", {}) == "tier: flagship"
    _rows(home, {"gpt-9-nova": {"context": 123456}})
    here = mr.registry_context_length("cpa/gpt-9-nova")
    _rows(home, mr.model_meta_to_send())
    assert mr.registry_context_length("cpa/gpt-9-nova") == here == 123456
    assert mp.flagship_model_match("cpa/gpt-9-nova", {}) == "tier: flagship"


@pytest.mark.parametrize("bare", ["llama-3.1-nemotron-70b-instruct", "nemotron-9-ultra"])
def test_nvidias_own_models_keep_their_vendor(home, bare):
    """Prism 08623d1f66d4: another route's bare id is not NVIDIA's row."""
    _rows(home, {f"nvidia/{bare}": {"tier": "flagship"}})
    assert mp.flagship_model_match(f"nvidia/{bare}", {}) == "tier: flagship"
    assert mp.flagship_model_match(bare, {}, "custom") is None


def test_nvidias_standard_row_lifts_the_ban_of_the_bare_id(home):
    """Prism 08623d1f66d4: no provider's rule turns this bare id into its ``nvidia/`` spelling."""
    bare = "llama-3.1-nemotron-70b-instruct"
    _rows(home, {bare: {"tier": "flagship"}})
    assert mp.flagship_model_match(f"nvidia/{bare}", {}, "nvidia") == "tier: flagship"
    _rows(home, {f"other/{bare}": {"tier": "standard"}})
    assert mp.flagship_model_match(f"nvidia/{bare}", {}, "nvidia") == "tier: flagship"
    _rows(home, {f"nvidia/{bare}": {"tier": "standard"}})
    assert mp.flagship_model_match(f"nvidia/{bare}", {}, "nvidia") is None


@pytest.mark.parametrize("tail", ["", ":free"])
@pytest.mark.parametrize("lane", ["openai-codex", "claude-apr", "cpa", "openrouter", "nvidia", "copilot"])
def test_a_lane_before_one_slash_of_a_row_key_is_not_a_vendor(home, monkeypatch, lane, tail):
    """Prism a934c00c38e3. ``openai/`` stays a vendor: on the Codex lane the bare id is not that row's."""
    from hermes_cli import models

    monkeypatch.setattr(models, "_KNOWN_PROVIDER_NAMES", models._KNOWN_PROVIDER_NAMES | {"copilot"})  # a plugin's
    _rows(home, {f"{lane}/{NEW}{tail}": {"tier": "flagship"}, "openai/gpt-9-sol": {"tier": "flagship"}})
    for model, provider in ((NEW, "openai-codex"), (NEW, None), (f"{lane}/{NEW}", None)):
        assert mp.flagship_model_match(model, {}, provider) == "tier: flagship", (model, provider)
    assert mp.flagship_model_match("gpt-9-sol", {}, "openai-codex") is None


@pytest.mark.parametrize("lane", ["claude-apr", "cpa"])
def test_a_lane_without_its_plugin_is_stripped_before_a_vendor_too(home, monkeypatch, lane):
    """The ban of ``cpa/anthropic/x`` is the ban of ``anthropic/x``, and a standard row there lifts it."""
    from hermes_cli import models

    monkeypatch.setattr(models, "_KNOWN_PROVIDER_NAMES", models._KNOWN_PROVIDER_NAMES - {lane})
    _rows(home, {f"{lane}/anthropic/claude-nova-9-1": {"tier": "flagship"}})
    assert mp.flagship_model_match("anthropic/claude-nova-9-1", {}) == "tier: flagship"
    _rows(home, {"anthropic/claude-nova-9-1": {"tier": "standard"}})
    assert mp.flagship_model_match("anthropic/claude-nova-9-1", {}) is None


@pytest.mark.parametrize("key", ["custom:spark", "openai-codex:auto", "openai-codex/auto", "openrouter/auto", "auto",
                                 "openai-codex:", "openai-codex/"])
def test_a_row_key_without_a_model_bans_nothing(home, key):
    _rows(home, {key: {"tier": "flagship"}})
    for model in ("spark", "auto", "openai-codex", "openrouter/auto", "gpt-9-sol", key):
        assert mp.flagship_model_match(model, {}) is None, model


@pytest.mark.parametrize("key", [f"custom:box:{NEW}", f"custom:box:{NEW}:free", f"custom:box:openai/{NEW}"])
def test_a_named_custom_endpoint_in_a_row_key_is_not_the_model(home, key):
    _rows(home, {key: {"tier": "flagship"}})
    mp.flagship_model_match(NEW, {})  # remembered before the endpoint exists
    (home / "config.yaml").write_text("providers:\n  box:\n    base_url: http://box.test/v1\n", encoding="utf-8")
    assert [mp.flagship_model_match(m, {}) for m in (NEW, f"custom:box:{NEW}")] == ["tier: flagship"] * 2
    assert mp.flagship_model_match("box", {}) is None


@pytest.mark.parametrize("text", [
    "{torn", "[]", "{}", '{"models": []}', '{"models": {}}', '{"models": {"gpt-9-nova": 3}}', None,
    *(json.dumps({"models": {NEW: {"tier": tier}}}) for tier in (3, None, "", ["flagship"])),
])
def test_bad_registry_keeps_the_last_good_tiers(home, text):
    from hermes_cli.model_registry import registry_context_length

    path = home / "config" / "model-meta.json"
    assert registry_context_length("gpt-9-sol") == 1000  # any reader of the view primes the tiers
    for _ in range(2):  # a second bad read does not lose them either
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text)
        assert mp.flagship_model_match(NEW, {}) == "tier: flagship"
        with pytest.raises(CronFlagshipRefused):
            admit("j", NEW, None)
        assert mp.flagship_model_match("gpt-9-sol", {}) is None
    _rows(home, {NEW: {"tier": "standard"}})  # only a row that says another known tier lifts the ban
    assert mp.flagship_model_match(NEW, {}) is None


def test_one_bad_row_leaves_the_other_rows_as_written(home):
    assert mp.flagship_model_match(NEW, {})
    _rows(home, {NEW: {"tier": 3}, "gpt-9-sol": {"tier": "flagship"}, "claude-nova-9-1": {"tier": "standard"}})
    assert [bool(mp.flagship_model_match(m, {})) for m in (NEW, "gpt-9-sol", "claude-nova-9-1")] == [True, True, False]


def test_profile_allowance_covers_a_tier_flagship_default(home):
    cfg = {"kanban": {"flagship_profile_allowances": {"tiresias": "Ace D1"}}}
    assert mp.profile_flagship_allowance("tiresias", NEW, cfg) == "Ace D1"
    assert mp.profile_flagship_allowance("other", NEW, cfg) is None
