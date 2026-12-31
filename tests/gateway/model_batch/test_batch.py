"""Batch model switch (t_3a66d7d5): real adapter session tasks, real /model and /reasoning handlers, real
SessionStore and chat pins; only ``switch_model`` (the catalogue lookup) is stubbed by the shared rig."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.model_batch.engine import ModelBatches, engine_of
from gateway.model_batch.records import BatchFiles
from gateway.model_batch.request import BatchRefused, parse_tokens, parse_until
from gateway.model_batch.selection import Actor
from gateway.model_batch.surfaces import perform, table, view
from tests.gateway.test_session_model_target_chat import OWNER, _Rig, _drained, _event, _src, _wait_for

A, B = "-100777", "-100888"
ACTOR = Actor("ace", {"telegram": frozenset({OWNER})})
TO = ["--model", "gpt-5.5", "--provider", "openrouter", "--reason", "Duet credit lapses"]


class _Batch(_Rig):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.engine = engine_of(self.runner)
        self.runner._background_tasks = set()
        self.titles = {}  # session id -> title; the shared rig's stand-in store has only the model write

        async def get_title(session_id):
            return self.titles.get(session_id)

        self.db.aio.sessions.get_title = get_title

    async def two_chats(self):
        return await self.chat(_src(A)), await self.chat(_src(B))

    async def run(self, *tokens, actor=ACTOR):
        batch, _ = await self.engine.switch(parse_tokens([*tokens]), actor)
        await self.settled(batch)
        return batch

    async def revert(self, *tokens):
        batch, _ = await self.engine.revert(parse_tokens(["--revert", *tokens]), ACTOR)
        await self.settled(batch)
        return batch

    async def settled(self, batch):
        # ... and the engine let go of the chats: until then a second engine finds them busy.
        await _wait_for(lambda: not any(row.in_hand for row in batch.rows) and not self.engine._tasks, "the batch")


def _states(batch):
    return {row.session_key: row.state for row in batch.rows}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return _Batch(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_a_batch_moves_each_chat_tells_it_why_and_revert_restores_what_each_had(rig):
    a, b = await rig.two_chats()
    await rig.runner._handle_model_command(_event("/model own-pick", _src(B)))
    batch = await rig.run("--all-active", *TO, "--effort", "high")
    assert _states(batch) == {a: "switched", b: "switched"}, table(view(batch, batch.rows))
    assert rig.pinned(a) == rig.pinned(b) == "gpt-5.5"
    assert len(rig.sent_with("by ace: Duet credit lapses")) == 2
    await rig.adapter.handle_message(_event("tick", _src(A), internal=True))
    await _wait_for(lambda: rig.turns, "the next turn")
    assert rig.turns[0] == ("tick", "gpt-5.5", "high")
    await _drained(rig, 60.0)

    await rig.revert()
    assert _states(batch) == {a: "reverted", b: "reverted"}, table(view(batch, batch.rows))
    assert rig.pinned(a) is None and rig.pinned(b) == "own-pick"
    await rig.adapter.handle_message(_event("tock", _src(A), internal=True))
    await _wait_for(lambda: len(rig.turns) == 2, "the turn after the revert")
    assert rig.turns[1][1] == "old-model" and rig.turns[1][2] != "high"


@pytest.mark.asyncio
async def test_a_dry_run_lists_the_chats_and_changes_nothing(rig):
    a, b = await rig.two_chats()
    batch = await rig.run("--all-active", *TO, "--dry-run")
    assert _states(batch) == {a: "planned", b: "planned"}
    assert {(row.from_model, row.to_model) for row in batch.rows} == {("old-model", "gpt-5.5")}
    rig.assert_nothing_written(a, b)
    assert not rig.adapter.sent
    with pytest.raises(BatchRefused, match="no batch"):
        await rig.engine.find()


@pytest.mark.asyncio
async def test_filters_choose_by_title_platform_profile_model_and_activity(rig, monkeypatch):
    a, b = await rig.two_chats()
    store = rig.runner.session_store
    rig.titles[store.entry_for(a).session_id] = "Duet use"
    await rig.runner._handle_model_command(_event("/model own-pick", _src(B)))

    async def chosen(*where):
        return set(_states(await rig.run("--where", *where, *TO, "--dry-run")))

    assert await chosen("title=duet USE") == {a}
    assert await chosen("model=own-pick") == {b}
    assert await chosen("platform=telegram", "profile=default", "provider=openrouter") == {a, b}
    assert await chosen("platform=discord,matrix") == set()
    assert await chosen("profile=aegis") == set()
    store.entry_for(a).updated_at = store.entry_for(b).updated_at.fromtimestamp(time.time() - 7200)
    assert await chosen("active=1") == {b}
    assert await chosen("active=3h") == {a, b}
    assert await chosen("active=3h,1h") == await chosen("active=1h,3h") == {a, b}

    # On its fallback, or with a lane chosen at agent start, a chat is found by the lane that serves it.
    live = SimpleNamespace(model="spare", provider="claude-apr")
    monkeypatch.setattr(rig.runner, "_resident_agent_for", lambda key: live if key == a else None)
    assert await chosen("provider=claude-apr", "model=spare", "active=3h") == {a}
    assert await chosen("provider=claude-apr", "model=old-model", "active=3h") == set()


@pytest.mark.asyncio
async def test_a_chat_in_mid_turn_is_switched_when_that_turn_ends(rig):
    a, b = await rig.two_chats()
    await rig.adapter.handle_message(_event("long turn", _src(A), internal=True))
    await _wait_for(lambda: rig.hold is not None, "the running turn")
    batch = await rig.run("--all-active", *TO)
    await _wait_for(lambda: batch.rows and any(row.mid_turn for row in batch.rows), "the deferred row")
    assert _states(batch) == {a: "waiting", b: "switched"}
    await rig.engine.tick()
    assert rig.pinned(a) is None
    rig.hold.set()
    await _wait_for(lambda: _states(batch)[a] == "switched", "the switch at the turn's end")
    assert rig.pinned(a) == "gpt-5.5"
    assert next(turn for turn in rig.turns if turn[0] == "long turn")[1] == "old-model"


@pytest.mark.asyncio
async def test_a_revert_cancels_a_chat_that_was_still_waiting(rig):
    a, _ = await rig.two_chats()
    await rig.adapter.handle_message(_event("long turn", _src(A), internal=True))
    await _wait_for(lambda: rig.hold is not None, "the running turn")
    batch = await rig.run(a, *TO)
    await rig.revert()
    rig.hold.set()
    await _drained(rig, 60.0)
    assert _states(batch) == {a: "cancelled"} and rig.pinned(a) is None


@pytest.mark.asyncio
async def test_a_revert_leaves_a_chat_alone_whose_model_was_changed_since(rig, monkeypatch):
    a, _ = await rig.two_chats()
    batch = await rig.run(a, *TO)
    await rig.runner._handle_model_command(_event("/model later-pick", _src(A)))
    await rig.revert()
    assert _states(batch) == {a: "kept"} and rig.pinned(a) == "later-pick"

    # An alias can name another endpoint of the same lane and model.
    store = rig.runner.session_store
    batch = await rig.run(a, *TO)
    store.set_model_override(a, {**store.get_model_override(a), "alias": "spare"})
    await rig.revert()
    assert _states(batch) == {a: "kept"} and store.get_model_override(a)["alias"] == "spare"

    # ... and one that the batch itself landed on goes back.
    from hermes_cli import model_switch
    await rig.runner._handle_model_command(_event("/model reset", _src(A)))
    real = model_switch.switch_model
    monkeypatch.setattr(model_switch, "switch_model", lambda **kw: _aliased(real(**kw), "spare"))
    batch = await rig.run(a, *TO)
    assert batch.rows[0].to_alias == "spare"
    await rig.revert()
    assert _states(batch) == {a: "reverted"} and rig.pinned(a) is None


@pytest.mark.asyncio
async def test_a_revert_leaves_a_later_choice_of_the_same_model_alone(rig):
    a, _ = await rig.two_chats()
    other = ["--model", "gpt-5.5-mini", *TO[2:]]
    first, second, third = [await rig.run(a, *to) for to in (TO, other, TO)]
    await rig.revert("--batch", first.id)
    assert _states(first) == {a: "kept"} and rig.pinned(a) == "gpt-5.5"

    # Newest first, each batch still finds the chat as it left it, also after a restart.
    rig.engine._batches = None
    for batch, left_on in ((third, "gpt-5.5-mini"), (second, "gpt-5.5")):
        assert _states(await rig.revert("--batch", batch.id)) == {a: "reverted"}
        assert rig.pinned(a) == left_on
    await rig.runner._handle_model_command(_event("/model reset", _src(A)))
    first, second = [await rig.run(a, *to) for to in (TO, other)]
    for batch in (second, first):
        assert _states(await rig.revert("--batch", batch.id)) == {a: "reverted"}
    assert rig.pinned(a) is None

    # The same model typed by hand is a later choice too.
    batch = await rig.run(a, *TO)
    await rig.runner._handle_model_command(_event("/model gpt-5.5 --provider openrouter", _src(A)))
    await rig.revert("--batch", batch.id)
    assert _states(batch) == {a: "kept"} and rig.pinned(a) == "gpt-5.5"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["_fallback_activated", "_pre_agent_fallback"])
async def test_a_chat_on_its_fallback_is_moved_back_to_its_own_lane(rig, monkeypatch, flag):
    a, b = await rig.two_chats()
    await rig.run(a, b, *TO)
    here = {"model": "gpt-5.5", "provider": "custom:openrouter"}  # the lane under another name, no fallback
    live = {a: SimpleNamespace(model="spare", provider="claude-apr", switch_model=lambda **_kw: None, **{flag: True}),
            b: SimpleNamespace(**here)}
    monkeypatch.setattr(rig.runner, "_resident_agent_for", live.get)
    monkeypatch.setattr(rig.runner, "_evict_cached_agent", lambda key: live.pop(key, None))
    listed = await rig.run(a, b, *TO, "--dry-run")
    assert _states(listed) == {a: "planned", b: "skipped"}
    assert "openrouter/gpt-5.5 (now on its fallback claude-apr/spare) -> openrouter/gpt-5.5" in table(view(listed, listed.rows))
    assert _states(await rig.run("--where", "provider=claude-apr", *TO)) == {a: "switched"}
    assert a not in live and rig.pinned(a) == "gpt-5.5"  # /model ran: the next turn starts on the chat's own lane
    assert rig.sent_with("Moved to `openrouter/gpt-5.5` (was `claude-apr/spare`)")
    assert _states(await rig.run(a, *TO)) == {a: "skipped"}


def _broken(**_kw):
    raise RuntimeError("no client")


def _on_spare(rig, monkeypatch, key, **agent):
    """*key*'s live agent serves on a lane that is not the chat's own; ``agent``: its flags and switch_model."""
    live = {key: (SimpleNamespace(**{"model": "spare", "provider": "claude-apr", "switch_model": lambda **_kw: None, **agent}), "sig")}
    monkeypatch.setattr(rig.runner, "_agent_cache", live, raising=False)
    monkeypatch.setattr(rig.runner, "_agent_cache_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(rig.runner, "_evict_cached_agent", lambda k, **_kw: live.pop(k, None))
    return live


@pytest.mark.asyncio
async def test_a_refused_move_off_the_fallback_is_a_failure(rig, monkeypatch):
    a, _ = await rig.two_chats()
    await rig.run(a, *TO)
    told = len(rig.sent_with("Moved to"))

    live = _on_spare(rig, monkeypatch, a, _fallback_activated=True, switch_model=_broken)
    batch = await rig.run(a, *TO)
    assert _states(batch) == {a: "failed"} and "no client" in batch.rows[0].note
    assert a in live and len(rig.sent_with("Moved to")) == told

    # A gateway that stopped after /model saved: the pin shows that the move landed, also when a second /model fails.
    live[a][0].switch_model = lambda **_kw: None
    batch = await rig.run(a, *TO)
    _on_spare(rig, monkeypatch, a, _fallback_activated=True, switch_model=_broken)
    batch.rows[0].state = "waiting"
    await rig.engine.tick()
    await rig.settled(batch)
    assert _states(batch) == {a: "switched"}


@pytest.mark.asyncio
async def test_a_newer_pick_after_a_move_off_the_fallback_is_kept_not_reverted(rig, monkeypatch):
    a, _ = await rig.two_chats()
    await rig.run(a, *TO, "--effort", "low")
    _on_spare(rig, monkeypatch, a, _fallback_activated=True)
    batch = await rig.run(a, *TO, "--effort", "high")
    await rig.runner._handle_model_command(_event("/model gpt-5.5 --provider openrouter", _src(A)))
    await rig.revert("--batch", batch.id)
    assert _states(batch) == {a: "kept"} and rig.engine._effort(a) == "high"

    # Without a newer pick the same kind of batch does go back, with its effort.
    await rig.runner._handle_reasoning_command(_event("/reasoning low", _src(A)))
    _on_spare(rig, monkeypatch, a, _fallback_activated=True)
    batch = await rig.run(a, *TO, "--effort", "high")
    await rig.revert("--batch", batch.id)
    assert _states(batch) == {a: "reverted"} and rig.engine._effort(a) == "low"

    # One whose /model is refused put nothing back, though the model reads right: it can be tried again.
    _on_spare(rig, monkeypatch, a, _fallback_activated=True)
    batch = await rig.run(a, *TO, "--effort", "high")
    live = _on_spare(rig, monkeypatch, a, _fallback_activated=True, switch_model=_broken)
    await rig.revert("--batch", batch.id)
    assert _states(batch) == {a: "switched"} and "not reverted: " in batch.rows[0].note
    live.clear()
    await rig.revert("--batch", batch.id)
    assert _states(batch) == {a: "reverted"} and rig.engine._effort(a) == "low"


@pytest.mark.asyncio
async def test_every_topic_of_the_chat_leaves_its_fallback_with_the_one_that_moves(rig, monkeypatch):
    ten, twenty, thirty = [await rig.chat(_src(A, thread_id=topic)) for topic in ("10", "20", "30")]
    other = await rig.chat(_src(B))
    await rig.run(ten, other, *TO)
    live = _on_spare(rig, monkeypatch, ten, _fallback_activated=True)
    live[twenty] = live[thirty] = live[other] = live[ten]
    closed = []
    monkeypatch.setattr(rig.runner, "_clear_fallback_for_user_route", lambda key, *_a, **_kw: closed.append(key))
    batch = await rig.run(ten, twenty, *TO)
    assert _states(batch) == {ten: "switched", twenty: "skipped"}
    assert set(live) == {other} and {twenty, thirty} <= set(closed) and other not in closed


@pytest.mark.asyncio
@pytest.mark.parametrize("own_lane_failed, state", [(False, "skipped"), (True, "planned")])
async def test_a_voice_turns_own_route_is_not_a_fallback(rig, monkeypatch, own_lane_failed, state):
    a, _ = await rig.two_chats()
    await rig.run(a, *TO)
    # As begin_voice_turn_route leaves it: the flag is set by the voice binding, the chat's own is in the state.
    _on_spare(rig, monkeypatch, a, _fallback_activated=True,
              _voice_route_state={"snapshot": {}, "_fallback_activated": own_lane_failed})
    assert _states(await rig.run(a, *TO, "--dry-run")) == {a: state}


@pytest.mark.asyncio
async def test_until_reverts_by_itself_also_after_a_restart(rig):
    a, _ = await rig.two_chats()
    batch = await rig.run(a, *TO, "--until", "+1h")
    batch.until = time.time() - 1
    files = BatchFiles(rig.engine._files._dir.parent.parent)
    files.save(batch)
    restarted = ModelBatches(rig.runner, files)
    await restarted.tick()
    await _wait_for(lambda: rig.pinned(a) is None, "the automatic revert")
    # the file: the row in memory says "reverted" a moment before it is saved
    await _wait_for(lambda: _states(BatchFiles(files._dir.parent.parent).load()[batch.id]) == {a: "reverted"}, "the saved revert")


@pytest.mark.asyncio
async def test_unknown_model_seat_pin_and_flagship_are_refused_before_any_change(rig, monkeypatch):
    a, b = await rig.two_chats()
    monkeypatch.setattr("hermes_cli.model_registry.catalog_for", lambda *_a, **_k: ("gpt-5.5", "gpt-5.5-mini"))
    with pytest.raises(BatchRefused, match="unknown model 'nope' on openrouter; it serves: gpt-5.5, gpt-5.5-mini"):
        await rig.run("--all-active", "--model", "nope", "--provider", "openrouter", "--reason", "x")
    with pytest.raises(BatchRefused, match="--pin-sub"):
        await rig.run("--all-active", "--provider", "claude-apx-3", "--reason", "x")
    monkeypatch.setattr("hermes_cli.model_policy.is_firepower_model", lambda *_a: True)
    with pytest.raises(BatchRefused, match="--allow-flagship"):
        await rig.run("--all-active", *TO)
    rig.assert_nothing_written(a, b)


@pytest.mark.asyncio
async def test_other_peoples_chats_and_a_profile_that_excludes_the_lane_are_skipped(rig, monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{OWNER},u2")
    theirs = await rig.chat(_src("999", chat_type="dm", user_id="u2"))
    mine = await rig.chat(_src(A))
    batch = await rig.run("--all-active", *TO)
    assert _states(batch) == {theirs: "skipped", mine: "switched"}
    assert next(row for row in batch.rows if row.session_key == theirs).note == "it is another person's chat"

    await rig.revert()
    rig.cfg_path.write_text(rig.cfg_path.read_text() + "\nmodel_catalog:\n  excluded_providers: [openrouter]\n")
    batch = await rig.run(mine, *TO)
    assert _states(batch) == {mine: "skipped"} and "excludes provider openrouter" in batch.rows[0].note
    assert rig.pinned(mine) is None


@pytest.mark.asyncio
async def test_compress_runs_before_the_switch_and_reports_both_sizes(rig, monkeypatch):
    a, _ = await rig.two_chats()
    seen = []

    async def compact(source, entry, history, request):
        seen.append((entry.session_key, rig.pinned(a)))
        return SimpleNamespace(status="compressed", text="", before_tokens=90000, after_tokens=12000)

    async def transcript(_sid):
        return [{"role": "user", "content": "x"}] * 6

    monkeypatch.setattr(rig.runner, "_run_manual_compression_outcome", compact)
    monkeypatch.setattr(rig.runner.async_session_store, "load_transcript", transcript, raising=False)
    batch = await rig.run(a, *TO, "--compress")
    assert seen == [(a, None)] and rig.pinned(a) == "gpt-5.5"
    assert "compressed yes 90,000 -> 12,000 tokens" in table(view(batch, batch.rows))

    async def refuse(*_a):
        return SimpleNamespace(status="noop", text="🗜️ No changes (manual — you ran /compress)", before_tokens=None, after_tokens=None)

    await rig.revert()
    monkeypatch.setattr(rig.runner, "_run_manual_compression_outcome", refuse)
    batch = await rig.run(a, *TO, "--compress")
    assert batch.rows[0].compressed == "no: No changes" and rig.pinned(a) == "gpt-5.5"


@pytest.mark.asyncio
async def test_the_slash_command_lists_first_and_moves_only_after_the_answer(rig, monkeypatch):
    a, b = await rig.two_chats()
    asked = {}

    async def confirm(**kw):
        asked.update(kw)

    monkeypatch.setattr(rig.runner, "_request_slash_confirm", confirm)
    monkeypatch.setattr("gateway.owner_reach.configured_owner_ids", lambda: {"telegram": frozenset({OWNER})})
    line = '/model-batch \u2014all-active --model gpt-5.5 --provider openrouter --reason "credit lapses"'
    await rig.runner._handle_model_batch_command(_event(line, _src()))
    assert rig.sent_with("2 to move") and "Move these 2 chats?" in asked["message"]
    rig.assert_nothing_written(a, b)
    assert "Cancelled" in await asked["handler"]("cancel")
    rig.assert_nothing_written(a, b)
    await asked["handler"]("once")
    await _wait_for(lambda: rig.sent_with("2 switched"), "the result")
    assert rig.pinned(a) == rig.pinned(b) == "gpt-5.5"

    rig.admins([])
    rig.runner.config.platforms[Platform.TELEGRAM].extra.clear()
    refused = await rig.runner._handle_model_batch_command(_event(line, _src(user_id="u2")))
    assert "only this gateway's owner" in refused


@pytest.mark.asyncio
async def test_with_approvals_off_the_slash_command_lists_and_moves_without_asking(rig, monkeypatch):
    a, b = await rig.two_chats()
    monkeypatch.setattr(rig.runner, "_read_user_config", lambda: {"approvals": {"mode": "off"}})
    answer, asked = _slash(rig, monkeypatch, "/model-batch --all-active --model gpt-5.5 --provider openrouter --reason off")
    assert "started" in await answer and not asked
    assert rig.sent_with("2 to move")
    await _wait_for(lambda: rig.sent_with("2 switched"), "the result")
    assert rig.pinned(a) == rig.pinned(b) == "gpt-5.5"


def _slash(rig, monkeypatch, line, user_id=OWNER):
    """The command's answer and what it asked, for a sender who is the owner or a listed admin."""
    asked = {}

    async def confirm(**kw):
        asked.update(kw)

    monkeypatch.setattr(rig.runner, "_request_slash_confirm", confirm)
    monkeypatch.setattr("gateway.owner_reach.configured_owner_ids", lambda: {"telegram": frozenset({OWNER})})
    return rig.runner._handle_model_batch_command(_event(line, _src(user_id=user_id))), asked


@pytest.mark.asyncio
async def test_a_yes_moves_only_the_chats_and_the_batch_that_were_listed(rig, monkeypatch):
    a, b = await rig.two_chats()
    call, asked = _slash(rig, monkeypatch, "/model-batch --all-active --model gpt-5.5 --provider openrouter --reason x")
    await call
    later = await rig.chat(_src("-100999"))
    await rig.runner._handle_model_command(_event("/model own-pick", _src(B)))
    await asked["handler"]("once")
    await _wait_for(lambda: rig.sent_with("1 switched"), "the result")
    assert (rig.pinned(a), rig.pinned(b), rig.pinned(later)) == ("gpt-5.5", "own-pick", None)

    call, asked = _slash(rig, monkeypatch, "/model-batch --revert")
    await call
    await rig.run(later, *TO)  # a newer batch
    await asked["handler"]("once")
    await _wait_for(lambda: rig.pinned(a) is None, "the revert of the listed batch")
    assert rig.pinned(later) == "gpt-5.5"


@pytest.mark.asyncio
async def test_a_platform_admin_who_is_not_the_owner_is_refused(rig, monkeypatch):
    rig.admins([OWNER, "u2"], dm=[OWNER, "u2"])
    a = await rig.chat(_src(A))
    batch = await rig.run(a, *TO)
    for args in ("--all-active --model gpt-5.5 --provider openrouter --dry-run", f"--status --batch {batch.id}", "--revert"):
        call, asked = _slash(rig, monkeypatch, f"/model-batch {args}", "u2")
        answer = await call
        assert "only this gateway's owner" in answer and batch.id not in answer and not asked, args
    assert rig.pinned(a) == "gpt-5.5"


@pytest.mark.asyncio
async def test_every_chat_a_yes_moves_is_posted_before_the_question(rig, monkeypatch):
    chats = [await rig.chat(_src(f"-100{n}")) for n in range(35)]
    ids = [rig.runner.session_store.entry_for(key).session_id for key in chats]
    line = "/model-batch --all-active --model gpt-5.5 --provider openrouter --reason x"
    call, asked = _slash(rig, monkeypatch, line)
    await call
    posted = "\n".join(rig.adapter.sent)
    assert "35 to move" in posted and all(sid in posted for sid in ids)
    assert "Move these 35 chats?" in asked["message"] and len(asked["message"]) < 500  # a prompt is cut to one message

    async def down(*_a, **_kw):
        return SimpleNamespace(success=False)

    monkeypatch.setattr(rig.adapter, "send", down)
    call, asked = _slash(rig, monkeypatch, line)
    assert "could not be posted" in await call and not asked


@pytest.mark.asyncio
async def test_where_others_read_other_chats_are_listed_only_in_the_owners_direct_messages(rig, monkeypatch):
    private, group = await rig.chat(_src("555", chat_type="dm")), await rig.chat(_src(A))
    store = rig.runner.session_store
    sid = store.entry_for(private).session_id
    rig.titles.update({sid: "Lab results", store.entry_for(group).session_id: "Looper"})
    asked, posts = {}, []

    async def confirm(**kw):
        asked.update(kw)

    async def send(chat_id, text, *_a, **_kw):
        posts.append((chat_id, text))
        return SimpleNamespace(success=chat_id != blocked)

    async def direct(user_id):
        return "dm-of-" + user_id

    monkeypatch.setattr(rig.runner, "_request_slash_confirm", confirm)
    monkeypatch.setattr(rig.adapter, "send", send)
    monkeypatch.setattr("gateway.owner_reach.configured_owner_ids", lambda: {"telegram": frozenset({OWNER})})
    line = f"/model-batch {sid} {group} --model gpt-5.5 --provider openrouter --reason maintenance"

    def shared():
        return "\n".join([text for chat, text in posts if chat == A] + [asked.get("message", "")])

    # No direct chat, or one that takes no message: refused before anything changed.
    for blocked, find in ((None, None), (f"dm-of-{OWNER}", direct)):
        if find is None:
            monkeypatch.delattr(type(rig.adapter), "direct_chat_id", raising=False)
        else:
            monkeypatch.setattr(rig.adapter, "direct_chat_id", find, raising=False)
        answer = await rig.runner._handle_model_batch_command(_event(line, _src(A)))
        assert "nothing was changed" in answer and not asked and sid not in answer + shared()
    rig.assert_nothing_written(private, group)

    blocked = None
    posts.clear()
    assert await rig.runner._handle_model_batch_command(_event(line, _src(A))) is None
    assert "2 to move" in shared() and "Looper" in shared()
    await asked["handler"]("once")
    await _wait_for(lambda: "2 switched" in shared(), "the result")
    assert "Lab results" not in shared() and sid not in shared()
    told = [text for chat, text in posts if chat == f"dm-of-{OWNER}"]
    assert len(told) == 2 and all("Lab results" in text and sid in text for text in told)
    in_direct = await rig.runner._handle_model_batch_command(_event("/model-batch --status", _src()))
    assert "Lab results" in in_direct and len(told) == 2


@pytest.mark.asyncio
async def test_only_the_owner_who_asked_may_answer(rig, monkeypatch):
    from approval import slash_confirm
    from gateway.approval_actor import slash_confirm_refusal

    a = await rig.chat(_src(A))
    monkeypatch.setattr("gateway.owner_reach.configured_owner_ids", lambda: {"telegram": frozenset({OWNER})})
    await rig.runner._handle_model_batch_command(
        _event(f"/model-batch {a} --model gpt-5.5 --provider openrouter --reason x", _src(A)))
    key = rig.runner._session_key_for_source(_src(A))
    confirm_id = slash_confirm.get_pending(key)["confirm_id"]
    try:
        for extra in ({}, {"group_allow_admin_from": ["u2"]}, {"group_allow_admin_from": [OWNER, "u2"]}):
            assert slash_confirm_refusal(key, confirm_id, "u2", extra=extra)
            assert slash_confirm_refusal(key, confirm_id, OWNER, extra=extra) is None
    finally:
        slash_confirm.clear(key)


@pytest.mark.asyncio
async def test_the_list_counts_unlisted_topics_that_share_the_model_choice(rig):
    ten, twenty = await rig.chat(_src(A, thread_id="10")), await rig.chat(_src(A, thread_id="20"))
    batch = await rig.run(ten, *TO, "--dry-run")
    assert batch.rows[0].others == 1 and "1 more sessions of that chat follow it" in table(view(batch, batch.rows))
    assert [row.others for row in (await rig.run(ten, twenty, *TO, "--dry-run")).rows] == [0, 0]


@pytest.mark.asyncio
async def test_a_chat_the_owner_can_no_longer_act_in_is_left_alone(rig, monkeypatch):
    a = await rig.chat(_src(A))
    batch, _ = await rig.engine.switch(parse_tokens([a, *TO]), ACTOR)
    monkeypatch.setattr(rig.runner, "_source_as_user", lambda *_a: None)  # before its task runs
    await rig.settled(batch)
    assert _states(batch) == {a: "failed"} and rig.pinned(a) is None


@pytest.mark.asyncio
async def test_an_alias_with_its_own_endpoint_is_refused(rig):
    a = await rig.chat(_src(A))
    rig.cfg_path.write_text(rig.cfg_path.read_text() + (
        "\nmodel_aliases:\n  theta: {model: theta-1, provider: custom, base_url: 'http://127.0.0.1:9/v1'}\n"))
    with pytest.raises(BatchRefused, match="endpoint of its own"):
        await rig.run(a, "--model", "theta", "--reason", "x")


@pytest.mark.asyncio
async def test_a_chat_on_an_adapter_that_cannot_admit_it_is_skipped_as_unsupported(rig, monkeypatch):
    a = await rig.chat(_src(A))
    monkeypatch.delattr(type(rig.adapter), "chat_refusal", raising=False)
    del rig.adapter.chat_refusal
    batch = await rig.run(a, *TO)
    assert batch.rows[0].state == "skipped" and batch.rows[0].note.startswith("unsupported adapter")


@pytest.mark.asyncio
async def test_status_and_revert_answer_only_for_the_chats_they_name(rig):
    a, b = await rig.two_chats()
    batch = await rig.run("--all-active", *TO)
    sid = rig.runner.session_store.entry_for(a).session_id
    status = await perform(rig.runner, parse_tokens([sid, "--status"]), ACTOR)
    assert [row["session_key"] for row in status["rows"]] == [a]
    with pytest.raises(BatchRefused, match="has no chat nope"):
        await perform(rig.runner, parse_tokens(["nope", "--status"]), ACTOR)
    reverted = await perform(rig.runner, parse_tokens([sid, "--revert"]), ACTOR)
    await rig.settled(batch)
    assert [row["session_key"] for row in reverted["rows"]] == [a]
    assert _states(batch) == {a: "reverted", b: "switched"}


@pytest.mark.asyncio
async def test_a_route_that_model_spells_in_another_way_is_switched_and_reverted(rig, monkeypatch):
    from hermes_cli import model_switch

    a, _ = await rig.two_chats()
    real = model_switch.switch_model

    def spelled(**kw):
        result = real(**kw)
        if kw["explicit_provider"] == "openai":
            result.new_model = "openai/" + kw["raw_input"]
        return result

    monkeypatch.setattr(model_switch, "switch_model", spelled)
    openai = ("--model", "gpt-5.5", "--provider", "openai", "--reason", "x")
    batch = await rig.run(a, *openai)
    row = batch.rows[0]
    assert (row.state, row.to_provider, row.to_model) == ("switched", "openrouter", "openai/gpt-5.5")
    assert (await rig.run(a, *openai, "--dry-run")).rows[0].note == "it already runs there"
    await rig.revert()
    assert _states(batch) == {a: "reverted"} and rig.pinned(a) is None

    # The lane renamed the model after the list was made: what landed is recorded, so it can go back.
    names = iter(["gpt-5.5-old"])
    monkeypatch.setattr(model_switch, "switch_model", lambda **kw: _named(real(**kw), next(names, "gpt-5.5-new")))
    batch = await rig.run(a, *openai)
    assert (batch.rows[0].state, batch.rows[0].to_model) == ("switched", "gpt-5.5-new")
    await rig.revert()
    assert _states(batch) == {a: "reverted"} and rig.pinned(a) is None

    rig.cfg_path.write_text(rig.cfg_path.read_text() + "\nmodel_catalog:\n  excluded_providers: [openrouter]\n")
    assert _states(await rig.run(a, *openai)) == {a: "skipped"}


@pytest.mark.asyncio
async def test_a_lane_move_asks_about_the_model_each_chat_keeps(rig, monkeypatch):
    from hermes_cli.model_switch import switch_model

    a, _ = await rig.two_chats()
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **kw: _on(switch_model(**kw), "trains"))
    monkeypatch.setattr("hermes_cli.model_selection_guards.selection_warnings", lambda model, *, provider, **_kw: (
        [SimpleNamespace(message=f"{provider} trains on {model}")] if provider == "trains" else []))
    with pytest.raises(BatchRefused, match="trains on old-model(.|\n)*--yes"):
        await rig.run(a, "--provider", "trains", "--reason", "x")
    rig.assert_nothing_written(a)


@pytest.mark.asyncio
async def test_a_lane_move_checks_the_model_each_chat_keeps(rig, monkeypatch):
    from hermes_cli.model_switch import switch_model

    a, b = await rig.two_chats()
    await rig.runner._handle_model_command(_event("/model big", _src(B)))
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **kw: _on(switch_model(**kw), "lane2"))
    monkeypatch.setattr("hermes_cli.model_registry.catalog_for", lambda *_a, **_k: ("old-model", "big"))
    monkeypatch.setattr("hermes_cli.model_policy.is_firepower_model", lambda model, *_a: model == "big")
    lane = ("--all-active", "--provider", "lane2", "--reason", "x")
    batch = await rig.run(*lane, "--dry-run")
    assert _states(batch) == {a: "planned", b: "skipped"}
    assert "needs --allow-flagship" in next(row for row in batch.rows if row.session_key == b).note
    assert set(_states(await rig.run(*lane, "--allow-flagship", "y", "--dry-run")).values()) == {"planned"}

    monkeypatch.setattr("hermes_cli.model_registry.catalog_for", lambda *_a, **_k: ("big",))
    batch = await rig.run(*lane, "--allow-flagship", "y")
    assert _states(batch) == {a: "skipped", b: "switched"} and rig.pinned(a) is None
    assert next(row for row in batch.rows if row.session_key == a).note.startswith("lane2 does not serve old-model")


def _named(result, model):
    result.new_model = model
    return result


def _aliased(result, alias):
    result.resolved_via_alias, result.alias_endpoint_applied = alias, True
    return result


def _on(result, provider):
    result.target_provider = provider
    return result


@pytest.mark.asyncio
async def test_an_automatic_revert_that_fails_is_tried_again_and_at_last_told(rig, monkeypatch):
    a, _ = await rig.two_chats()
    batch = await rig.run(a, *TO, "--until", "+1h")
    real = rig.runner._handle_model_command

    async def down(_event):
        return "❌ the lane is down"

    monkeypatch.setattr(rig.runner, "_handle_model_command", down)
    for left in (4, 3, 2, 1, 0):
        batch.until = time.time() - 1
        await rig.engine.tick()
        await rig.settled(batch)
        assert _states(batch) == {a: "switched"} and bool(batch.until) == bool(left)
        assert bool(rig.sent_with("the lane is down")) == (not left)
    monkeypatch.setattr(rig.runner, "_handle_model_command", real)
    batch.until, batch.until_tries = time.time() - 1, 1
    await rig.engine.tick()
    await rig.settled(batch)
    assert _states(batch) == {a: "reverted"} and view(batch, batch.rows)["until"] is None


@pytest.mark.asyncio
async def test_effort_goes_back_after_a_stop_between_the_switch_and_its_record(rig):
    a, _ = await rig.two_chats()
    await rig.run(a, *TO, "--effort", "high")
    saved = []
    save = rig.engine._files.save
    rig.engine._files.save = lambda b: (saved.append((b.rows[0].state, b.rows[0].landed_effort)), save(b))
    await rig.revert()
    assert rig.engine._effort(a) == "reset"
    saved.clear()
    await rig.run(a, *TO, "--effort", "high")
    assert ("waiting", "high") in saved  # on disk before /model and /reasoning ran


@pytest.mark.asyncio
async def test_turn_ends_do_not_compact_more_chats_at_once_than_allowed(rig, monkeypatch):
    a, _ = await rig.two_chats()
    await rig.adapter.handle_message(_event("long turn", _src(A), internal=True))
    await _wait_for(lambda: rig.hold is not None, "the running turn")
    batch = await rig.run(a, *TO, "--compress")
    await _wait_for(lambda: batch.rows[0].mid_turn, "the deferred row")
    for _ in range(3):
        await rig.engine._slots.acquire()
    rig.hold.set()
    await _drained(rig, 60.0)
    assert _states(batch) == {a: "waiting"} and rig.pinned(a) is None
    for _ in range(3):
        rig.engine._slots.release()
    await rig.engine.tick()
    await _wait_for(lambda: _states(batch)[a] == "switched", "the switch at the next tick")


@pytest.mark.parametrize("tokens,why", [
    (["--model", "m", "--reason", "x"], "name session ids"),
    (["s1", "--all-active", "--model", "m", "--reason", "x"], "not both"),
    (["--all-active", "--model", "m"], "--reason is required"),
    (["--all-active", "--reason", "x"], "name a --model"),
    (["--where", "colour=red", "--model", "m", "--reason", "x"], "unsupported --where"),
    (["--all-active", "--model", "m", "--reason", "x", "--effort", "huge"], "unknown --effort"),
    (["--revert", "--all-active"], "take only --batch"),
    (["--all-active", "--model", "m", "--reason", "x", "--until", "2020-01-01"], "in the past"),
])
def test_requests_without_a_meaning_are_refused(tokens, why):
    with pytest.raises(BatchRefused, match=why):
        parse_tokens(tokens)


def test_until_reads_durations_epochs_and_iso_times():
    assert parse_until("+6h", now=1000.0) == 1000.0 + 6 * 3600
    assert parse_until("5000", now=1000.0) == 5000.0
    assert parse_until("2030-01-01T00:00:00+00:00", now=1000.0) == 1893456000.0
