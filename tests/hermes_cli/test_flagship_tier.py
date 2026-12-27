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
    if key.endswith(":free"):  # the untagged sibling is another id
        assert mp.flagship_model_match(NEW, {}) is None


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
])
def test_vendor_and_tag_row_covers_dotted_and_dated_spellings(home, key, model):
    _rows(home, {key: {"tier": "flagship"}})
    with pytest.raises(CronFlagshipRefused):
        admit("j", model, None)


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
def test_unreadable_view_leaves_the_word_test(home, text):
    path = home / "config" / "model-meta.json"
    path.unlink()
    if text is not None:
        path.write_text(text)
    assert mp.flagship_model_match(NEW, {}) is None
    assert mp.flagship_model_match("claude-fable-5-2", {}) == "fable"


def test_profile_allowance_covers_a_tier_flagship_default(home):
    cfg = {"kanban": {"flagship_profile_allowances": {"tiresias": "Ace D1"}}}
    assert mp.profile_flagship_allowance("tiresias", NEW, cfg) == "Ace D1"
    assert mp.profile_flagship_allowance("other", NEW, cfg) is None
