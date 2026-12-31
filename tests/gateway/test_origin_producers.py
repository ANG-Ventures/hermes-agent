"""Single-part provenance at the last trusted producer, before the first durable write."""
from types import SimpleNamespace

import pytest

from agent.turn_context import _stage_turn_user_message
from gateway.config import Platform
from gateway.platforms.base import MessageEvent, merge_pending_message_event
from gateway.platforms.api_server_openai_routes import _parse_conversation_history
from gateway.run_goals import GatewayGoalsMixin
from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_results import run_as_claimed
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools.delegate_tool_fork import fork_run_inputs


def _stage(agent, text, **kwargs):
    return _stage_turn_user_message(agent, text, None, None, None, None, None)[0]


def _gateway(event):
    agent = SimpleNamespace()
    agent.run_conversation = lambda text, **kw: _stage(agent, text, **kw)
    token = _SESSION_TURN_EVENT.set(event)
    try:
        row = run_as_claimed(agent, event.text, {})
    finally:
        _SESSION_TURN_EVENT.reset(token)
    prepared = SimpleNamespace(persist_user_message=None, message_text=event.text, persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner=None)
    fallback = GatewayTurnPersistenceMixin._hmwa_user_transcript_entry(event, prepared, 1)
    assert row.get("origin") == fallback.get("origin")
    assert row["content"] == fallback["content"] == event.text
    return row


def _typed(text, source=None, **kwargs):
    """A person's message as its adapter hands it on."""
    event = MessageEvent(text=text, source=source or SessionSource(Platform.TELEGRAM, "chat", user_id="ace"), **kwargs)
    event.record_said(text)
    return event


def _spans(row):
    return (row.get("display_metadata") or {}).get("origin_spans")


def _events():
    source = SessionSource(Platform.TELEGRAM, "chat")
    for kind in ("kanban", "goal", "process", "cron"):
        yield GatewayGoalsMixin._synthetic_prompt_event(source, "same", internal=True, wake_kind=kind)
    person = MessageEvent(text="same", source=source, metadata={"origin": "wake"})
    person.record_said("same")
    yield person
    steer = MessageEvent(text="same", source=source)
    steer._leftover_steer = True
    yield steer


def test_single_part_store(tmp_path):
    child = SimpleNamespace(platform="subagent", _fork_history=[])
    frame, _ = fork_run_inputs(child, "same")
    rows = [_gateway(event) for event in _events()] + [_stage(child, frame)]
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        for i, row in enumerate(rows):
            seed_session(db, str(i), "cli")
            seed_messages(db, str(i), row)
        assert [conversation(db, str(i))[0].get("origin") for i in range(len(rows))] == [
            "wake", "continuation", "wake", "cron", "human", "steer", "branch_task"]
    finally:
        db.close()


@pytest.mark.parametrize("claim", [{}, {"origin": "human"}])
def test_client_history(tmp_path, claim):
    history, error = _parse_conversation_history([{"role": "user", "content": "same", **claim}])
    assert error is None
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, "api", "api_server")
        seed_messages(db, "api", *history)
        assert conversation(db, "api")[0].get("origin") == "client"
    finally:
        db.close()


def test_an_event_nobody_flagged_has_no_writer():
    """The gateway builds many events itself. Only the receiving adapter's note says a person typed one."""
    from gateway import written

    source = SessionSource(Platform.TELEGRAM, "chat", user_id="ace")
    bot = SessionSource(Platform.DISCORD, "chat", user_id="b", is_bot=True)
    assert "origin" not in _gateway(MessageEvent(text="same", source=source))
    assert "origin" not in _gateway(_typed("same", bot))
    forwarded = MessageEvent(text="same", source=source)
    forwarded.record_said("same", forwarded=True)
    assert "origin" not in _gateway(forwarded)
    for stored in ("wake", "cron", "human", None):
        again = MessageEvent(text="same", source=source, _written=written.of_row({"content": "same", "origin": stored}, "same"))
        assert _gateway(again).get("origin") == stored
    assert "origin" not in _gateway(MessageEvent(
        text="cut", source=source, _written=written.of_row({"content": "same", "origin": "human"}, "cut")))


def test_goal_turns_are_not_a_persons():
    from gateway.slash_commands_goals import GatewayGoalCommandsMixin as Goals

    queued = []
    runner = SimpleNamespace(_adapter_and_key_for=lambda e: (object(), "k"), _enqueue_fifo=lambda k, turn, a: queued.append(turn))
    for kickoff in (True, False):
        Goals._enqueue_goal_turn(runner, _typed("/goal ship"), "same", label="t", kickoff=kickoff)
    assert [_gateway(turn).get("origin") for turn in queued] == [None, "continuation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [False, True])
async def test_a_hooks_words_are_nobodys(monkeypatch, observed):
    from gateway.run_inbound_hooks import GatewayInboundHooksMixin
    from hermes_cli import lifecycle

    async def rewrite(*_args, **_kwargs):
        return [{"action": "rewrite", "text": "the hook's words"}]
    monkeypatch.setattr(lifecycle, "ainvoke_hook", rewrite)
    event = _typed("same")
    event._busy_observed = observed
    out = await GatewayInboundHooksMixin._hm_pre_gateway_dispatch_hook(SimpleNamespace(), event, event.source)
    assert out.text == "the hook's words"
    row = _gateway(out)
    assert "origin" not in row and _spans(row) is None


@pytest.mark.parametrize("kind, origin", [("kanban", "wake"), ("goal", "continuation"), ("cron", "cron")])
def test_a_merge_names_each_part(kind, origin):
    source = SessionSource(Platform.TELEGRAM, "chat", user_id="ace")
    slot = {"s": GatewayGoalsMixin._synthetic_prompt_event(source, "report", internal=True, wake_kind=kind)}
    merge_pending_message_event(slot, "s", _typed("ship it"), merge_text=True)
    merge_pending_message_event(slot, "s", _typed("and test"), merge_text=True)
    row = _gateway(slot["s"])
    assert row["content"] == "report\nship it\nand test" and "origin" not in row
    assert _spans(row) == [[origin, None, 6], ["human", None, 7, 1], ["human", None, 8, 1]]


def test_a_persons_burst_is_the_persons():
    slot = {"s": _typed("ship it")}
    merge_pending_message_event(slot, "s", _typed("and test"), merge_text=True)
    row = _gateway(slot["s"])
    assert row["origin"] == "human" and _spans(row) is None


def test_an_ended_goal_leaves_the_persons_part():
    from gateway.goal_chain import shed_goal_prompt

    source = SessionSource(Platform.TELEGRAM, "chat", user_id="ace")
    event = GatewayGoalsMixin._synthetic_prompt_event(source, "go on", internal=True, wake_kind="goal")
    event._goal_prompt = "go on"
    merge_pending_message_event({"s": event}, "s", _typed("ship it"), merge_text=True)
    shed_goal_prompt(event)
    assert _gateway(event)["origin"] == "human"


def test_a_restart_replay_keeps_the_parts():
    import json
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs

    source = SessionSource(Platform.TELEGRAM, "chat", user_id="ace")
    slot = {"s": GatewayGoalsMixin._synthetic_prompt_event(source, "report", internal=True, wake_kind="kanban")}
    merge_pending_message_event(slot, "s", _typed("ship it"), merge_text=True)
    fields, refused = event_fields(slot["s"])
    assert refused is None
    replay = MessageEvent(text=slot["s"].text, source=source, **event_kwargs(json.loads(json.dumps(fields))))
    assert _spans(_gateway(replay)) == [["wake", None, 6], ["human", None, 7, 1]]


def _admitted(row):
    from gateway import written

    event = MessageEvent(text=row["payload"]["text"], source=SessionSource(Platform.LOCAL, "chat"))
    event._goal_reply = ()
    event._written = written.claimed(row)
    return _gateway(event)


def test_an_admitted_input_is_stamped():
    from gateway.session_display import admit_display
    from gateway.session_queue_batch import compile_claim
    from gateway.written import envelope_spans
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

    def row(text, **payload):
        return dict(request_id="r", admission_id=text, principal_id="ace", seq=1, payload={"text": text, **payload})
    typed = row("same")
    native = row("same", native_text_v1={"written": envelope_spans(_typed("same"))})
    unnamed = row("same", native_text_v1={})
    goal = dict(row("same", local_automation_v1={"identity": "x"}), request_id='["goal-continuation", 1]')
    bot = dict(row("same", local_automation_v1={"identity": "x"}), request_id="bot:1")
    resumed = dict(row("same"), resumed_writer=("continuation",))
    assert [_admitted(r).get("origin") for r in (typed, native, unnamed, goal, bot, resumed)] == [
        "human", "human", None, "continuation", None, "continuation"]
    assert [_admitted(row("same", **flag)).get("origin") for flag in (
        {"unattended": True}, {"finite": True}, {"cli_turn_v1": {"turn_author": {"id": "b"}}},
        admit_display({"display_kind": "hidden"}))] == [None] * 4
    assert _admitted(row("same", **admit_display({"title_preview": "same"})))["origin"] == "human"

    for by, origin in ((dict(principal_id=CRON_PRINCIPAL_ID), "cron"), (dict(request_id="hosted:1"), "client")):
        assert _admitted(dict(row("same"), **by))["origin"] == origin
    assert "origin" not in _admitted(row("same", kanban_card_v1={"id": 1}))

    for origin in (None, "continuation"):
        assert _admitted(row("same", cli_turn_v1={"host_prompt": {"origin": origin}})).get("origin") == origin

    notice = dict(row("done", local_automation_v1={"identity": "job"}), request_id='["completion", 1]')
    batch = _admitted(compile_claim(typed, [typed, notice]))
    texts, end = [], 0
    for i, (kind, _uid, length, *gap) in enumerate(_spans(batch)):
        end += (gap[0] if gap else 2) if i else 0
        texts.append((kind, batch["content"][end:end + length]))
        end += length
    assert texts == [("context_note", "[User message]"), ("human", "same"),
                     ("context_note", "[Internal notification, not user input]"), ("wake", "done")]


async def _executed(authority, ref, admission_id, monkeypatch):
    """The event the authority runs for one committed admission, as its drain claims it."""
    from gateway.session_authority import admission_row
    from gateway.session_ingress import execute_admission

    seen = []

    async def handle(event):
        seen.append(event)
    monkeypatch.setattr(authority.runner, "_handle_message", handle)
    admissions = authority.persistence.admissions
    while (row := admissions.claim(epoch=authority.epoch, session_id=ref.session_id)).admission_id != admission_id:
        admissions.settle(epoch=authority.epoch, admission_id=row.admission_id, generation=row.generation, outcome="completed")
    await execute_admission(authority, ref, admission_row(admissions.get(admission_id=admission_id)))
    [event] = seen
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, origin", [
    ("typed", "human"), ("unrecorded", None), ("viewer", "human"), ("directive", None), ("notice", "wake")])
async def test_the_authority_stamps_the_turn_it_runs(tmp_path, monkeypatch, sent, origin):
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from gateway.session_ingress_context import native_callback
    from gateway.written import note_directive
    from tests.gateway.test_automation_notification_category import _native_owner

    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    try:
        ref = SessionRef("default", authority.logical_owner(metadata["gateway_session_id"]))
        if sent == "notice":
            event = MessageEvent(text="same", source=source, internal=True, metadata=dict(metadata))
            receipt = await authority.admit_automation(adapter, event, "same")
        elif sent in ("typed", "unrecorded"):
            event = MessageEvent(text="same", source=adapter.build_source(
                chat_id="42", chat_type="dm", user_id="42", user_name="human", message_id="m2"), message_id="m2")
            if sent == "typed":
                event.record_said("same")
            with native_callback(runner, event, tmp_path):
                receipt = await authority.admit_native(event)
        else:
            if sent == "directive":
                note_directive(authority.sessions[ref.session_id].host_prompts, {"type": "send", "message": "same"}, "")
            actor = SessionActor("viewer", "default", frozenset({"session:submit"}), "viewer")
            receipt = await authority.submit(
                actor, Submission(request_id="v", ref=ref, payload={"text": "same"}, intent="queue"))
        event = await _executed(authority, ref, receipt.admission_id, monkeypatch)
        assert _gateway(event).get("origin") == origin
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_directive_names_the_one_input_that_sends_it(tmp_path, monkeypatch):
    """Committed with that input, so a restart keeps it, and used up by it: the same words typed next are a person's."""
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from gateway.written import note_directive
    from tests.gateway.test_automation_notification_category import _native_owner

    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    try:
        monkeypatch.setattr(authority, "_schedule_admitted", lambda *_a: None)
        ref = SessionRef("default", authority.logical_owner(metadata["gateway_session_id"]))
        prompts = authority.sessions[ref.session_id].host_prompts
        note_directive(prompts, {"type": "send", "message": "mine"}, "mine")
        assert not prompts  # the person's own words handed back
        note_directive(prompts, {"type": "send", "message": "ship it", "goal_resume": True}, "")
        actor = SessionActor("viewer", "default", frozenset({"session:submit"}), "viewer")

        async def send(request_id):
            return (await authority.submit(actor, Submission(
                request_id=request_id, ref=ref, payload={"text": "ship it"}, intent="queue"))).admission_id
        first = await send("a")
        assert await send("a") == first  # a client's retry of the same request
        second = await send("b")
        prompts.clear()  # the next owner's memory
        rows = [authority.persistence.admissions.get(admission_id=i) for i in (first, second)]
        from gateway.session_authority import admission_row
        assert [_admitted(admission_row(r)).get("origin") for r in rows] == ["continuation", "human"]
    finally:
        runner.session_store.close_all_db_handles()


def test_a_messages_own_line_feed_can_be_the_join():
    from session_rules.origin import Part, fit_parts, span_list

    parts = [Part("wake", None, "done\n"), Part("human", None, "ship it\n"), Part("human", None, "and test")]
    fit = fit_parts("done\nship it\nand test", parts)
    assert fit and span_list(fit) == [["wake", None, 4], ["human", None, 7, 1], ["human", None, 8, 1]]
    assert fit_parts("done\nship it\nor not", parts) is None


def test_a_resent_ask_keeps_its_writer():
    from gateway.written import of_row
    from session_rules.origin import Part

    def carrier(*spans):
        return {"content": "memo\n\nreport\n\nship it", "display_metadata": {"origin_spans": [["summary", None, 4], *spans]}}
    both = carrier(["wake", None, 6], ["human", "u1", 7])
    assert of_row(both, "ship it") == (Part("human", None, "ship it"),)
    assert [p.origin for p in of_row(both, "report\n\nship it")] == ["wake", "human"]
    assert [p.origin for p in of_row(both, both["content"])] == ["summary", "wake", "human"]
    assert of_row(both, "it") == of_row(both, "ship it now") == ()


def test_the_writer_is_not_part_of_the_retry_identity():
    from gateway.session_ingress_media import ingress_fingerprint
    from persistence.authority.vocabulary import retry_input

    old = {"text": "same", "native_text_v1": {"event": {}, "source": {}}}
    new = {"text": "same", "native_text_v1": {**old["native_text_v1"], "written": [["human", None, 4]]}}
    assert retry_input(new) == retry_input(old) and ingress_fingerprint(new) == ingress_fingerprint(old)
    noted = {"host_prompt": {"origin": None}}
    assert retry_input({"text": "same", "cli_turn_v1": noted}) == {"text": "same"}
    assert retry_input({"text": "same", "cli_turn_v1": {**noted, "clarify_batch": True}}) == {
        "text": "same", "cli_turn_v1": {"clarify_batch": True}}


def test_the_writer_does_not_split_a_batch(monkeypatch):
    from gateway import session_queue_batch
    from gateway.platforms import base

    monkeypatch.setattr(base, "_reply_anchor_for_event", lambda _event: "topic")
    live = SimpleNamespace(source=SessionSource(Platform.TELEGRAM, "chat"))
    keys = [session_queue_batch._native_key(live, {"principal_id": "ace", "payload": {"text": text, "native_text_v1": {
        "event": {}, "source": {}, "written": [["human", None, len(text)]]}}}) for text in ("ship it", "and test")]
    assert keys[0] is not None and keys[0] == keys[1]


def test_a_host_scaffold_is_not_the_persons():
    event = _typed("ship it")
    event.text = "[IMPORTANT: skill loaded]\n\n" + event.text
    row = _gateway(event)
    assert "origin" not in row and _spans(row) == [[None, None, 27], ["human", None, 7, 0]]


def test_tui_stamps_only_what_a_person_sent():
    from gateway.written import note_host_prompt, take_host_prompt
    from tui_gateway.session_workdir import _submitted_origin

    session = {}
    assert _submitted_origin(session, "same", None) == "human"
    assert _submitted_origin(session, "same", "hidden") is None
    assert _submitted_origin({"_hosted_room_task": {}, **session}, "same", None) == "human"
    assert _submitted_origin({"_hosted_room_task": {"id": 1}}, "same", None) == "client"
    prompts = session.setdefault("_host_prompts", {})
    for origin in ("wake", "continuation", None):
        note_host_prompt(prompts, "same", origin)
        assert _submitted_origin(session, "same", None) == origin
        take_host_prompt(prompts, " same ")
        assert _submitted_origin(session, "same", None) == "human"


def test_each_command_names_one_input():
    """Two commands can hand out the same text before the client sends either."""
    from gateway.written import client_origin, note_directive, note_host_prompt, take_host_prompt

    prompts = {}
    for resumed in ({"goal_resume": True}, {"goal_resume": True}, {}):
        note_directive(prompts, {"type": "send", "message": "ship it", **resumed}, "")
    seen = []
    for _ in range(4):
        seen.append(client_origin(prompts, "ship it"))
        take_host_prompt(prompts, "ship it")
    assert seen == [None, None, None, "human"]  # which command's text it is cannot be told while they differ
    for _ in range(2):
        note_directive(prompts, {"type": "send", "message": "ship it", "goal_resume": True}, "")
    for origin in ("continuation", "continuation", "human"):
        assert client_origin(prompts, "ship it") == origin
        take_host_prompt(prompts, "ship it")
    assert not prompts
    for origin in ("wake", "continuation"):  # sent in either order: the first one sent does not name the second
        note_host_prompt(prompts, "go", origin)
    for origin in (None, None, "human"):
        assert client_origin(prompts, "go") == origin
        take_host_prompt(prompts, "go")


@pytest.mark.asyncio
@pytest.mark.usefixtures("authority_cwd_in_tmp")
async def test_a_forwarded_peers_words_are_not_a_persons(tmp_path, monkeypatch):
    """The A2A forward commits only the text; the session's policy names the peer."""
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from tests.gateway.test_automation_notification_category import _native_owner

    runner, authority, _adapter, _source, _metadata = await _native_owner(tmp_path, monkeypatch, "human-1")
    monkeypatch.setattr(authority, "_schedule", lambda _ref: None)
    connection = AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: None), {"user_id": "producer"})
    try:
        reply = await connection.dispatch({"id": 1, "method": "a2a.forward", "params": dict(
            agent="dev", tenant="", peer="peer-bot", context_id="c", input_id="i1", text="do X")})
        ref = SessionRef("default", reply["result"]["session_id"])
        event = await _executed(authority, ref, reply["result"]["admission_id"], monkeypatch)
        assert event.text == "do X" and "origin" not in _gateway(event)
    finally:
        await connection.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.parametrize("sent, text, origin", [
    ("{goal}", "{goal}", "continuation"), ("fix the parser", "fix the parser", "human"),
    ("{goal} mine", "{goal} mine", "human"), ("@file:a\n\n{goal}", "@file:a\n\n{goal}", "continuation")])
def test_a_resume_token_vouches_only_for_the_goal_text(tmp_path, monkeypatch, sent, text, origin):
    from hermes_cli.goal_command import resume_token
    from hermes_cli.goals import GoalManager
    from gateway import session_ancillary
    from gateway.session_queue_batch import _refresh_resumes

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(session_ancillary, "physical_target", lambda _authority, _ref: "goal-chat")
    manager = GoalManager("goal-chat")
    manager.set("ship it")
    goal = manager.next_continuation_prompt()
    authority = SimpleNamespace(profile_id=str(tmp_path))
    store = SimpleNamespace(lineage=SimpleNamespace(tip=lambda key: key))
    row = dict(request_id="r", admission_id="a", principal_id="ace", seq=1, payload={
        "text": sent.format(goal=goal), "cli_turn_v1": {"goal_resume": resume_token(manager.state, goal)}})
    claimed = _refresh_resumes(authority, store, None, [row])
    stored = _admitted(claimed)
    assert (stored["content"], stored["origin"]) == (text.format(goal=goal), origin)


@pytest.mark.parametrize("retired", [False, True])
def test_retry_of_pre_origin_chat_history(api, owner, retired):
    from agent.route_note_ingest import relabel_client_history
    from gateway.session_api_turn import admit_api_turn
    from persistence.authority.runtime import Delete
    from persistence.core.errors import AuthorityRefusal

    prior = [{"role": "user", "content": "prior"}, {"role": "assistant", "content": "reply"}]
    args = dict(session_id="retry", request_id="chat:scope:once", user_message="next")
    original = admit_api_turn(api, conversation_history=prior, **args)[2]
    store = owner.persistence
    if retired:
        claimed = store.admissions.claim(epoch=owner.epoch, session_id="retry")
        store.admissions.settle(epoch=owner.epoch, admission_id=claimed.admission_id,
                                generation=claimed.generation, outcome="completed")
        session = store.sessions.get("retry")
        store.runtime.mutate(owner.epoch, principal_id="api", session_id="retry", request_id="delete",
                             expected_revision=session.runtime_revision, expected_generation=session.runtime_generation,
                             command=Delete(), owner=None)

    stamped = relabel_client_history(prior)
    retry = admit_api_turn(api, conversation_history=stamped, **args)[2]
    assert retry["admission_id"] == original["admission_id"]
    if not retired:
        assert retry["payload"]["api_turn_v1"]["history"] == prior
    for changed in ([dict(stamped[0], content="edited"), stamped[1]], stamped[:1]):
        with pytest.raises(AuthorityRefusal, match="admission_conflict"):
            admit_api_turn(api, conversation_history=changed, **args)
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        admit_api_turn(api, conversation_history=stamped, relay_metadata={"origin": "client"}, **args)
    for surface in ("hud", "voice-live"):
        payload = dict(original["payload"], surface_v1={"surface": surface})
        with pytest.raises(AuthorityRefusal, match="admission_conflict"):
            store.admissions.admit(epoch=owner.epoch, principal_id="api", session_id="retry",
                                   request_id=args["request_id"], payload=payload)


def test_retry_preserves_client_fields_and_original_stamp(api, owner):
    from gateway.session_api_turn import admit_api_turn
    from persistence.core.errors import AuthorityRefusal

    history, error = _parse_conversation_history([{"role": "user", "content": "prior", "origin": "human"}])
    assert error is None
    args = dict(session_id="retry", request_id="chat:scope:once", user_message="next", conversation_history=history)
    first = admit_api_turn(api, relay_metadata={"other": 1, "origin": "client"}, **args)[2]
    assert first["payload"]["api_turn_v1"]["history"][0]["origin"] == "client"
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        admit_api_turn(api, relay_metadata={"other": 1}, **args)
