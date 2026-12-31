"""The ways a person branches a chat, each through its own entry point on the store of one profile home.

``seed_source(home, messages)`` creates the chat ``SOURCE_OF[entry]`` names; ``branch(home, entry)`` branches it and returns
the child's id. A test runs ``branch`` in its own process, and in a child process that is killed on the way.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from persistence.conversation.messages import ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope

#: ``runtime``: ``session.mutate branch`` on the gateway's authority (Desktop, the classic CLI, ACP). ``cli``: ``/branch`` of a
#: CLI that writes its own store. ``tui``: ``session.branch`` and Desktop's seeded child. ``seed``: the same child written at
#: the first prompt, after the write at create failed. ``gateway``: ``/branch`` in a messenger.
ENTRIES = ("runtime", "cli", "tui", "seed", "gateway")
_LOCAL = dict(request_id="chat-branches", source="cli", model="m", toolsets=[])


def _source(store, session_id, messages):
    store.messages.replace_transcript(session_id, messages, ReplaceMode.DESTRUCTIVE)
    return session_id


@contextmanager
def _session_store(home):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    with mock.patch.object(run, "_load_gateway_config", dict):
        store = SessionStore(home / "sessions", GatewayConfig())
        try:
            yield store
        finally:
            store.close_all_db_handles()


@contextmanager
def _authority(home):
    from gateway.session_authority import SessionAuthority
    from gateway.session_controls import AuthorityConnection
    with _session_store(home) as store:
        db = store.persistence
        runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False,
                                 _evict_cached_agent=lambda route: None, _cached_agent_for=lambda route: None,
                                 _adapter_for_source=lambda source: None)
        authority = SessionAuthority(runner, profile_id="owned", instance_id="owner", persistence=db,
                                     epoch=db.runtime.begin_epoch(instance_id="owner"))
        yield authority, AuthorityConnection(authority, object(), {"user_id": "human"})


def _telegram():
    from gateway.config import Platform
    from gateway.session import SessionSource
    return SessionSource(platform=Platform.TELEGRAM, user_id="17", chat_id="17", chat_type="dm")


def seed_source(home, entry, messages) -> str:
    """The chat *entry* branches, holding *messages*; its id."""
    if entry == "runtime":
        from gateway.session_local import create_local_session

        async def create():
            with _authority(home) as (authority, connection):
                sid = create_local_session(authority, connection.actor, {**_LOCAL, "cwd": str(home)}).session_id
                await connection.close()
                return _source(authority.persistence, sid, messages)
        return asyncio.run(create())
    if entry == "gateway":
        with _session_store(home) as store:
            return _source(store.persistence, store.get_or_create_session(_telegram()).session_id, messages)
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="source", source="cli"))
        return _source(store, "source", messages)


def _branch_runtime(home, source_id):
    async def run():
        with _authority(home) as (authority, connection):
            row = authority.persistence.sessions.get(source_id)
            reply = await connection.dispatch({"id": 1, "method": "session.mutate", "params": {
                "session_id": source_id, "request_id": "branch", "expected_revision": row.runtime_revision,
                "expected_generation": row.runtime_generation, "operation": "branch", "payload": {}}})
            await connection.close()
            assert "result" in reply, reply
            return reply["result"]["branched_session_id"]
    return asyncio.run(run())


def _branch_cli(home, source_id):
    from cli import HermesCLI
    from hermes_cli.worker_session_store import WorkerSessionStore
    from tests.hermes_cli.test_branch_command import _mock_cli
    cli = _mock_cli(WorkerSessionStore())
    try:
        cli.session_id, cli.session_start = source_id, datetime.now()
        cli.conversation_history = cli._session_db.get_messages_as_conversation(source_id)
        HermesCLI._handle_branch_command(cli, "/branch")
    finally:
        cli._session_db.close()
    return cli.session_id, cli.conversation_history


def _branch_tui(home, source_id):
    from tui_gateway import server
    with open_persistence(profile_scope(home=home)) as store:
        history = server._branch_parent_history(
            [m.as_openai_message() for m in store.messages.read_resume_conversations(source_id).display], source_id, store)
        server._persist_branch(store, "child", source_id, "Branch", history, source="desktop", cwd=None,
                               profile_name="default", model="m", copy_fields=server._BRANCH_COPY_FIELDS, compensate=True)
    return "child", history


def _branch_seed(home, source_id):
    import threading

    from tui_gateway import server
    with open_persistence(profile_scope(home=home)) as store:
        history = server._branch_parent_history(
            [m.as_openai_message() for m in store.messages.read_resume_conversations(source_id).display], source_id, store)
    session = {"session_key": "child", "parent_session_id": source_id, "seeded": True, "history": history,
               "history_lock": threading.Lock(), "source": "desktop", "profile_home": str(home), "cwd": str(home)}
    assert server._persist_session_row_for_submit(1, session, "") is None
    return "child", history


def _branch_gateway(home, source_id):
    from gateway.platforms.event import MessageEvent
    from tests.gateway.test_branch_routing_columns import _make_branch_runner
    with _session_store(home) as store:
        runner = _make_branch_runner(store)
        asyncio.run(runner._handle_branch_command(MessageEvent(text="/branch --here", source=_telegram(), message_id="m1")))
        return store.get_or_create_session(_telegram()).session_id


def branch_and_history(home, entry, source_id) -> tuple[str, list]:
    """The child's id, and the messages the client holds and goes on from; none where the child is read from the store."""
    if entry in ("runtime", "gateway"):
        child, history = {"runtime": _branch_runtime, "gateway": _branch_gateway}[entry](home, source_id), []
    else:
        child, history = {"cli": _branch_cli, "tui": _branch_tui, "seed": _branch_seed}[entry](home, source_id)
    assert child != source_id
    return child, history


def branch(home, entry, source_id) -> str:
    return branch_and_history(home, entry, source_id)[0]
