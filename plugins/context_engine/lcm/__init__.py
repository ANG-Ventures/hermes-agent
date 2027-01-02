"""Hermes LCM Plugin — Lossless Context Management.

Replaces the built-in ContextCompressor with a DAG-based context engine
that persists every message and provides structured retrieval tools.

Based on the LCM paper by Ehrlich & Blackman (Voltropy PBC, Feb 2026).
"""

import json
import logging
import os
import sqlite3
import threading
import time
import weakref
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)


def get_recall_policy() -> str:
    """Load the canonical product policy without making bare imports package-dependent."""
    from .guidance import get_recall_policy as _get_recall_policy

    return _get_recall_policy()


def _env_flag_enabled(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _make_wrapped_handler(tool_name: str, engine):
    """Route a registered lcm_* tool through the engine dispatch path."""
    def _wrapped(args: dict, **kwargs) -> str:
        return engine.handle_tool_call(tool_name, args, **kwargs)
    return _wrapped


def _host_forwards_registered_tool_messages(ctx) -> bool:
    """Return whether ctx.register_tool handlers receive active messages.

    Hermes Agent's current registry dispatch passes task_id/user_task to
    plugin tools, but not the active conversation messages list. Registering
    duplicate lcm_* tool names on that host makes the model call the registry
    handler instead of the native context-engine dispatch branch, so LCM loses
    current-turn ingest before lcm_grep/lcm_expand style recovery.

    Keep plugin-side tool registration opt-in until a host explicitly
    advertises that registered context-engine handlers receive messages.
    """
    capability = getattr(ctx, "context_engine_tool_handlers_receive_messages", False)
    if callable(capability):
        try:
            capability = capability()
        except Exception:
            return False
    return bool(capability)


def _engine_bound_session_id(engine) -> str:
    """Return the lifecycle/ingest session bound on an LCM engine.

    ``current_session_id`` is an operator-facing foreground view and can differ
    from the bound ingest session while an auxiliary side channel is active.
    Post-turn ingest rebinding must use the bound id or it can append a resumed
    foreground turn to a stale auxiliary child.
    """
    return str(
        getattr(engine, "bound_session_id", "")
        or getattr(engine, "_session_id", "")
        or ""
    )


def _ensure_engine_bound_to_session(
    active_engine,
    session_id: str,
    *,
    platform: str = "",
    conversation_id: str = "",
) -> None:
    session_id = str(session_id or "")
    if session_id and _engine_bound_session_id(active_engine) != session_id:
        active_engine.on_session_start(
            session_id,
            platform=platform,
            conversation_id=conversation_id or None,
        )


def _hook_question_date(payload: dict) -> object:
    """Return an explicit turn anchor without inventing event time."""
    explicit = payload.get("question_date") or payload.get("question_as_of")
    if explicit:
        return explicit
    history = payload.get("conversation_history")
    if not isinstance(history, list):
        return None
    user_message = str(payload.get("user_message") or "")
    for message in reversed(history):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if user_message and isinstance(content, str) and content != user_message:
            continue
        timestamp = message.get("timestamp")
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            try:
                return datetime.fromtimestamp(
                    float(timestamp), tz=timezone.utc
                ).date().isoformat()
            except (OverflowError, OSError, ValueError):
                return None
        if isinstance(timestamp, str) and timestamp.strip():
            return timestamp.strip()
    return None


def _answer_ready_baseline(active_engine, question: str, payload: dict):
    """Return caller-supplied exact refs or create one bounded product baseline."""
    baseline_refs = payload.get("baseline_refs")
    if isinstance(baseline_refs, (list, tuple)):
        return tuple(baseline_refs)
    raw = active_engine.handle_tool_call(
        "lcm_recall",
        {
            "query": question,
            "include": "verbatim",
            "detail": "answer_ready",
            "limit": 25,
            "scope_bias": 0.0,
            "include_occurrence_time": True,
        },
    )
    recalled = json.loads(raw) if isinstance(raw, str) else raw
    hits = recalled.get("hits") if isinstance(recalled, dict) else None
    candidates = []
    for hit in hits if isinstance(hits, list) else []:
        if not isinstance(hit, dict):
            continue
        exact_ref = str(hit.get("exact_ref") or "").strip()
        quote = str(hit.get("content") or hit.get("snippet") or "")
        if exact_ref and quote:
            candidates.append({"exact_ref": exact_ref, "quote": quote})
        elif hit.get("store_id") is not None and quote:
            candidates.append(
                {
                    "store_id": hit.get("store_id"),
                    "content_offset": hit.get("content_offset", 0),
                    "content": quote,
                }
            )
    return tuple(candidates)


def _effective_preanswer_mode(config) -> str:
    if not bool(getattr(config, "preanswer_evidence_enabled", False)):
        return "off"
    raw = str(getattr(config, "preanswer_evidence_mode", "") or "").strip().casefold()
    if not raw:
        return "legacy_selective"
    return raw if raw in {"off", "legacy_selective", "requirements_v1"} else "off"


def _pre_llm_context(active_engine, recall_policy: str, payload: dict) -> dict:
    """Keep ordinary baseline bytes, or add one bounded product-owned delta."""
    enabled_toolsets = payload.get("enabled_toolsets")
    context_engine_enabled = not (
        isinstance(enabled_toolsets, (list, tuple, set, frozenset))
        and "context_engine" not in enabled_toolsets
    )
    config = getattr(active_engine, "_config", None)
    mode = _effective_preanswer_mode(config)
    if mode == "off" or not context_engine_enabled:
        return {"context": recall_policy}
    try:
        from .recall_scope import recall_reader

        question = str(payload.get("user_message") or "").strip()
        if not question:
            return {"context": recall_policy}
        question_date = _hook_question_date(payload)
        active_engine = recall_reader(active_engine)  # the refs below are read from its store, not only searched

        if mode == "requirements_v1":
            from .answer_contract import compile_answer_contract
            from .evidence_compiler import compile_preanswer_evidence

            contract = compile_answer_contract(question, question_date)
            if contract.status != "planned":
                return {"context": recall_policy}
            baseline_was_internal = not isinstance(
                payload.get("baseline_refs"), (list, tuple)
            )
            baseline_refs = _answer_ready_baseline(active_engine, question, payload)
            result = compile_preanswer_evidence(
                question,
                engine=active_engine,
                baseline_refs=baseline_refs,
                question_as_of=question_date,
                retrieve=lambda recall_args: active_engine.handle_tool_call(
                    "lcm_recall", recall_args
                ),
                enabled=True,
                render_baseline_context=baseline_was_internal,
            )
            try:
                active_engine._last_preanswer_evidence_trace = result
            except Exception:
                pass
            context = result.get("context") if isinstance(result, dict) else None
            if not isinstance(context, str) or not context:
                return {"context": recall_policy}
            return {"context": f"{recall_policy}\n\n{context}"}

        from .selective_recall import (
            build_selective_session_bundle,
            route_selective_recall,
        )

        route = route_selective_recall(question, question_date)
        if route["route"] == "ordinary":
            # This branch deliberately performs no recall, session load, or
            # auxiliary-model call.  The ordinary policy bytes stay identical.
            return {"context": recall_policy}

        # Official Hermes hook payloads do not currently include answer-ready
        # refs.  Create that bounded baseline in product code when absent; the
        # benchmark bridge supplies its frozen cached baseline and skips this
        # retrieval, preserving those search bytes exactly.
        baseline_refs = _answer_ready_baseline(active_engine, question, payload)

        result = build_selective_session_bundle(
            question,
            engine=active_engine,
            baseline_refs=baseline_refs,
            question_date=question_date,
            enabled=True,
        )
        compiler_result = None
        selector_usage = None
        if bool(getattr(config, "selective_compiler_enabled", False)):
            try:
                from .selective_compiler import (
                    call_selective_auxiliary_selector,
                    compile_selective_evidence,
                    prepare_selective_compiler,
                )

                compiler_refs = []
                for raw in [*baseline_refs, *(result.get("evidence") or [])]:
                    if not isinstance(raw, dict):
                        continue
                    exact_ref = str(raw.get("exact_ref") or "").strip()
                    quote = str(raw.get("quote") or raw.get("content") or "")
                    if exact_ref and quote:
                        compiler_refs.append(
                            {
                                "exact_ref": exact_ref,
                                "quote": quote,
                                "date": raw.get("date"),
                            }
                        )
                prepared = prepare_selective_compiler(
                    question,
                    baseline_refs=compiler_refs,
                    question_date=question_date,
                    engine=active_engine,
                )
                if prepared["status"] == "selector_required":
                    proposal, selector_usage = call_selective_auxiliary_selector(
                        prepared,
                        model=str(
                            getattr(config, "selective_compiler_model", "") or ""
                        ),
                        timeout_seconds=8.0,
                    )
                    compiler_result = compile_selective_evidence(
                        question,
                        engine=active_engine,
                        compiler_refs=prepared["compiler_refs"],
                        selector_proposal=proposal,
                        question_date=question_date,
                        enabled=True,
                    )
            except Exception as exc:
                logger.warning("LCM selective compiler failed open: %s", exc)
    except Exception as exc:  # pragma: no cover - outer host safety net
        logger.warning("LCM pre-answer evidence failed open: %s", exc)
        return {"context": recall_policy}
    try:
        active_engine._last_preanswer_evidence_trace = (
            {
                **compiler_result,
                "session_bundle": result,
                "selector_usage": selector_usage,
            }
            if isinstance(compiler_result, dict)
            else result
        )
    except Exception:
        pass
    augmentations = []
    session_context = result.get("context") if isinstance(result, dict) else None
    compiler_context = (
        compiler_result.get("context") if isinstance(compiler_result, dict) else None
    )
    for value in (session_context, compiler_context):
        if isinstance(value, str) and value:
            augmentations.append(value)
    if not augmentations:
        return {"context": recall_policy}
    return {"context": f"{recall_policy}\n\n" + "\n\n".join(augmentations)}


def forget_sessions(session_ids, hermes_home: str, budget_s: float, still_deleted) -> bool | None:
    """Remove deleted chats from this home's ``lcm.db``: their messages, and the summary nodes that hold only them.
    Their files under ``lcm-large-outputs/`` go too, and their messages in ``lcm-archive.db``. None when the store is not
    this home's own: it keeps all it has, and no later call will change that.

    The host calls it after a chat delete commits, also in a process that never built an engine (``hermes sessions
    delete``), so it opens an engine of its own and closes it. ``register()`` is not run: it would replace the
    process's per-turn ingest hook. False when *budget_s* ran out before both files were done; it raises, with
    the name of the file, when another writer holds either for longer than ``moved_rows.LOCK_WAIT_S``, when one is
    damaged, or when another home that uses the file has a chat of the same id: a row does not say whose it is, so
    that id stays and the others go. A damaged ``lcm-archive.db`` does not keep the chat in ``lcm.db``. The host then
    calls it again. A chat that *still_deleted* no longer names has come back, and what it stored since stays.
    """
    from .config import LCMConfig
    from .externalize import remove_externalized_payloads
    from .moved_rows import moved_rows
    from .own_store import ARCHIVE_NAME, is_own_store

    config, session_ids = LCMConfig.from_env(), set(session_ids)
    # A profile can have payload files and no lcm.db: its rows went to the launch profile's LCM_DATABASE_PATH before.
    store_path = _store_path(hermes_home, config)
    try:
        if not store_path.exists() and not store_path.with_name(ARCHIVE_NAME).exists():
            return True
        if not is_own_store(store_path, hermes_home):
            return None
        with moved_rows(store_path) as moved:
            return _forget_in_store(store_path, config, hermes_home, moved, session_ids, budget_s, still_deleted)
    finally:  # the folder is this home's own, whatever became of the store
        files = remove_externalized_payloads(session_ids, config=config, hermes_home=hermes_home,
                                             still_deleted=still_deleted)
        logger.info("LCM removed %d payload file(s) of %d deleted session(s)", files, len(session_ids))


def _store_path(hermes_home: str, config=None) -> Path:
    from .config import LCMConfig
    return Path((config or LCMConfig.from_env()).database_path_for(hermes_home) or Path(hermes_home) / "lcm.db")


def held_sessions(session_ids, hermes_home: str) -> set[str]:
    """Which of these chats, all deleted by the user, this home's ``lcm.db`` or ``lcm-archive.db`` still has rows of. None
    when the store is not this home's own."""
    from .config import weekly_cleanup_enabled
    from .index_pass import held_sessions as held
    from .own_store import is_own_store
    if not weekly_cleanup_enabled():
        return set()
    store_path = _store_path(hermes_home)
    found = held(store_path, session_ids)
    return found if found and is_own_store(store_path, hermes_home) else set()


def clear_index(hermes_home: str, budget_s: float) -> None:
    """Take the words of deleted chats out of the search indexes of ``lcm.db``, for about *budget_s* seconds of a pass
    that begins once a week at most. The host calls it every minute."""
    from .config import weekly_cleanup_enabled, weekly_cleanup_max_word_mb
    from .index_pass import clear_index as clear
    if weekly_cleanup_enabled() and (most := weekly_cleanup_max_word_mb()):
        clear(_store_path(hermes_home), budget_s, most * 1e6)


def _forget_in_store(store_path: Path, config, hermes_home: str, moved, session_ids, budget_s: float, still_deleted) -> bool:
    from .command import _delete_clean_candidates_atomically  # seconds of imports a home without LCM is spared
    from .dag import delete_messages_in_steps
    from .engine import LCMEngine
    from .moved_rows import LOCK_WAIT_S, naming, wait_for_the_store
    from .sqlite_util import _temporary_sqlite_busy_timeout

    deadline = time.monotonic() + budget_s
    with naming(store_path.name):
        wait_for_the_store(store_path)
        moved.note(session_ids)
        engine = LCMEngine(config=config, hermes_home=hermes_home, stores_messages=False)
    try:
        conn = engine._store.connection
        assert conn is not None

        held: dict[str, str] = {}

        def deleted_here(asked):
            """Without the ids another home has a chat of. Asked under the write lock, which that home's first engine
            needs before it can store a message."""
            gone = set(still_deleted(asked))
            for home in engine._dag.other_homes(conn, store_path, hermes_home):
                kept = gone - still_deleted(gone, home) if gone else set()
                held.update(dict.fromkeys(kept, home))
                gone -= kept
            return gone

        with _temporary_sqlite_busy_timeout([conn], int(LOCK_WAIT_S * 1000)):
            with naming(store_path.name):
                if not delete_messages_in_steps(engine, session_ids, budget_s, deleted_here):
                    return False
                counts = _delete_clean_candidates_atomically(engine, session_ids, moved=moved, still_deleted=deleted_here)
                logger.info("LCM forgot %d deleted session(s), with %d summary node(s)", len(session_ids), counts["nodes_deleted"])
            # Last: until lcm.db has let go of the chats, these rows say whose a summary's sources are.
            done = _forget_moved(moved, session_ids, max(0.0, deadline - time.monotonic()), deleted_here)
            if done:
                try:
                    engine._dag.trim_deleted_messages(conn)
                except sqlite3.Error as exc:  # the chats are gone; the next delete trims
                    logger.info("LCM did not trim its list of deleted messages: %s", exc)
                if theirs := sorted(held.keys() & session_ids):
                    raise RuntimeError(f"{store_path} is also used by {held[theirs[0]]}, which has a session of the same id "
                                       f"({', '.join(theirs)}), and a message does not say which home it is of")
            return done
    finally:
        engine.shutdown()


def _forget_moved(moved, session_ids, budget_s: float, still_deleted) -> bool:
    from .moved_rows import ARCHIVE_NAME, naming
    with naming(ARCHIVE_NAME):
        return moved.forget(session_ids, budget_s, still_deleted)


# One lock for each session that is being stored without an engine; it goes when the last turn end lets go of it.
_TURN_END_LOCKS: weakref.WeakValueDictionary[tuple[str, str], threading.Lock] = weakref.WeakValueDictionary()
_TURN_END_LOCKS_GUARD = threading.Lock()


def _turn_end_lock(hermes_home: str, session_id: str) -> threading.Lock:
    """Two turn ends of one session can overlap although its turns do not: the host leaves a hook that runs longer than
    `plugins.hook_callback_timeout` behind, still running, and goes on with the session's next turn (t_58e9ec8c)."""
    with _TURN_END_LOCKS_GUARD:
        return _TURN_END_LOCKS.setdefault((hermes_home, session_id), threading.Lock())


def _store_without_engine(session_id: str, history: list, hermes_home: str, *, platform: str, conversation_id: str) -> None:
    """Store a turn of a session that has no LCM engine, under its own id, with an engine that lives for this call only
    (t_843e8f7c). Another agent's engine is never used for it: that mixed two chats (t_5bf22b96). A message without a
    host id is not stored: nothing tells whether an earlier turn end stored it, so it would be stored every turn."""
    from hermes_cli.config import load_config_readonly

    from .aux_session import _delegate_child
    from .config import LCMConfig, one_config_read
    from .engine import LCMEngine
    from .host_uid import first_time, is_projected_orphan, uids_of

    # The hook outlives the engine that registered it: LCM can be switched off by now. A delegate child is not stored.
    selected = (load_config_readonly().get("context") or {}).get("engine")
    if str(selected or "").strip() != "lcm" or _delegate_child() is not None:
        return
    with _turn_end_lock(hermes_home, session_id):
        with one_config_read():
            # By id: each turn compares the history anew, and after the built-in compressor has shortened it, a comparison
            # by text finds no start and stores the whole of it again every turn.
            # Not registered: another turn end of this session would take it, and find it closed.
            engine = LCMEngine(config=replace(LCMConfig.from_env(), replay_identity="uid"), hermes_home=hermes_home,
                               registers=False)
            engine.stores_rows_without_id = False
        try:
            if first_time(engine._store, "no engine", session_id):
                logger.warning("LCM session=%s has no engine of its own: its turns are stored at their end only", session_id)
            without_id = sum(not uids_of(msg) and not is_projected_orphan(msg) for msg in history)
            if without_id and first_time(engine._store, "no engine, no ids", session_id):
                logger.warning("LCM session=%s has no engine of its own, and %d of its %d messages have no host id: "
                               "messages without one are not stored", session_id, without_id, len(history))
            engine.on_session_start(session_id, platform=platform, conversation_id=conversation_id or None)
            engine.ingest(history)
        finally:
            engine.shutdown()


@lru_cache(maxsize=1)
def _skill_root() -> Path:
    return Path(__file__).resolve().parent / "skills" / "hermes-lcm"


def register(ctx):
    """Plugin entry point — register the LCM context engine and tools."""
    from .config import LCMConfig, one_config_read
    from .engine import LCMEngine, resolve_active_lcm_engine
    from .schemas import (
        LCM_GREP,
        LCM_RECALL,
        LCM_QUERY_STATE,
        LCM_COMPUTE,
        LCM_COMPILE_EVIDENCE,
        LCM_EVIDENCE_PACK,
        LCM_RETRIEVE,
        LCM_RECENT,
        LCM_LOAD_SESSION,
        LCM_DESCRIBE,
        LCM_EXPAND,
        LCM_EXPAND_QUERY,
        LCM_STATUS,
        LCM_INSPECT,
        LCM_DOCTOR,
    )

    # Resolve hermes_home for profile-scoped storage
    hermes_home = ""
    try:
        from hermes_cli.config import get_hermes_home
        hermes_home = str(get_hermes_home())
    except Exception:
        import os
        hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))

    with one_config_read():
        engine = LCMEngine(config=LCMConfig.from_env(), hermes_home=hermes_home)

    # Register as the context engine (replaces ContextCompressor)
    ctx.register_context_engine(engine)

    # Ship the same recall contract through both Hermes plugin skill
    # registration (explicit qualified loads) and the installer's ordinary
    # profile skill link (normal discovery). Older hosts simply lack this
    # capability and keep their existing schema-driven behavior.
    skill_root = _skill_root()
    register_skill = getattr(ctx, "register_skill", None)
    if callable(register_skill):
        try:
            register_skill(
                "hermes-lcm",
                skill_root,
                description=(
                    "Use, configure, diagnose, and recall exact evidence "
                    "with the Hermes-LCM lossless context plugin."
                ),
            )
        except Exception as exc:
            logger.warning(
                "LCM bundled skill registration did not complete; normal "
                "profile skill discovery may still be available: %s",
                exc,
            )

    # Subscribe to the host's explicit subagent lifecycle events when available.
    # These carry the child_session_id/parent_session_id linkage directly, so LCM
    # can identify a subagent session from the host's own signal instead of
    # walking the call stack and reading private agent attributes. Hosts without
    # a plugin hook bus simply skip this and fall back to the legacy frame walk.
    register_hook = getattr(ctx, "register_hook", None)
    if callable(register_hook):
        from .aux_session import record_subagent_start, record_subagent_stop
        try:
            register_hook("subagent_start", lambda **payload: record_subagent_start(payload))
            register_hook("subagent_stop", lambda **payload: record_subagent_stop(payload))
        except Exception as exc:
            logger.info(
                "LCM explicit subagent-lineage hooks unavailable on this Hermes "
                "host; auxiliary detection uses the legacy frame-walk fallback: %s",
                exc,
            )

        # Hermes invokes this hook after the context engine has received
        # on_session_start(). Resolve through LCM's own registry so merely
        # loading the plugin cannot inject guidance when another context
        # engine is serving the turn. Capture one validated policy value for
        # deterministic, byte-stable injection across eligible turns.
        try:
            recall_policy = get_recall_policy()

            def _on_pre_llm_call(**payload):
                session_id = str(payload.get("session_id") or "")
                conversation_id = str(
                    payload.get("conversation_id")
                    or payload.get("gateway_session_key")
                    or ""
                )
                active_engine = resolve_active_lcm_engine(
                    session_id=session_id,
                    conversation_id=conversation_id,
                    hermes_home=hermes_home,
                )
                if active_engine is None or getattr(active_engine, "name", None) != "lcm":
                    return None
                return _pre_llm_context(active_engine, recall_policy, payload)

            register_hook("pre_llm_call", _on_pre_llm_call)
        except Exception as exc:
            logger.warning(
                "LCM recall-policy hook registration did not complete; "
                "tool schemas remain available: %s",
                exc,
            )

    # Register tools via the plugin registry only on hosts that preserve the
    # active messages=... contract for registered context-engine tools.
    # Older/current Hermes hosts already expose lcm_* correctly through the
    # native context-engine schema/dispatch path (Path B). Registering duplicate
    # names through the plugin registry (Path A) on message-blind hosts would
    # shadow Path B and lose current-turn ingest, so the Path B fallback is the
    # expected healthy behavior there.
    _TOOLS = [
        ("lcm_grep", LCM_GREP, "🔍"),
        ("lcm_recall", LCM_RECALL, "🧠"),
        ("lcm_query_state", LCM_QUERY_STATE, "🧾"),
        ("lcm_compute", LCM_COMPUTE, "🧮"),
        ("lcm_compile_evidence", LCM_COMPILE_EVIDENCE, "🧷"),
        ("lcm_evidence_pack", LCM_EVIDENCE_PACK, "📦"),
        ("lcm_retrieve", LCM_RETRIEVE, "🧭"),
        ("lcm_recent", LCM_RECENT, "🕒"),
        ("lcm_load_session", LCM_LOAD_SESSION, "📋"),
        ("lcm_describe", LCM_DESCRIBE, "📊"),
        ("lcm_expand", LCM_EXPAND, "🔎"),
        ("lcm_expand_query", LCM_EXPAND_QUERY, "❓"),
        ("lcm_status", LCM_STATUS, "💚"),
        ("lcm_inspect", LCM_INSPECT, "🧭"),
        ("lcm_doctor", LCM_DOCTOR, "🏥"),
    ]
    register_tool = getattr(ctx, "register_tool", None)
    if callable(register_tool) and _host_forwards_registered_tool_messages(ctx):
        for name, schema, emoji in _TOOLS:
            try:
                register_tool(
                    name=name,
                    toolset="context_engine",
                    schema=schema,
                    handler=_make_wrapped_handler(name, engine),
                    description=schema.get("description", ""),
                    emoji=emoji,
                )
            except Exception as exc:
                logger.warning(
                    "LCM plugin-registry tool registration for %s did not complete; "
                    "LCM tools remain available through context-engine schemas: %s",
                    name,
                    exc,
                )
    elif callable(register_tool):
        logger.info(
            "LCM tools are available through context-engine schemas "
            "(expected Path B fallback on this Hermes host). Standalone "
            "plugin-registry tool registration (Path A) requires message-aware "
            "handlers and is not required here."
        )
    else:
        logger.info(
            "LCM tools are available through context-engine schemas (Path B); "
            "plugin-registry tool registration is unavailable on this Hermes "
            "host and is not required."
        )

    register_command = getattr(ctx, "register_command", None)
    slash_enabled = _env_flag_enabled("LCM_ENABLE_SLASH_COMMAND", default=False)
    if callable(register_command) and slash_enabled:
        from .command import handle_lcm_command

        register_command(
            "lcm",
            lambda raw_args: handle_lcm_command(raw_args, engine),
            description="LCM status and diagnostics",
        )
    elif callable(register_command):
        logger.info("LCM slash command registration disabled (set LCM_ENABLE_SLASH_COMMAND=1 to enable /lcm)")
    else:
        logger.info("LCM slash command registration unavailable on this Hermes host; continuing without /lcm")

    # Register a post_llm_call hook so every completed turn is persisted to
    # the durable store, regardless of whether compression triggers.  Without
    # this, short WebUI conversations (which never expire and may never hit
    # the compression threshold) are invisible to LCM forever.
    #
    # The hook fires once per turn after the tool-calling loop completes and
    # receives conversation_history including the assistant response.  The
    # existing _ingest_messages cursor prevents duplicates if compress() runs
    # later the same turn.
    #
    # register() runs once per AIAgent build (load_context_engine re-registers
    # into a fresh collector each time), but the plugin manager lives for the
    # whole process. The hook therefore holds no engine and replaces any
    # earlier LCM hook instead of stacking: a strong capture kept every
    # evicted agent's engine, and its three lcm.db connections, alive forever
    # (default gateway EMFILE, 2026-10-23: 1987 open lcm.db handles).
    try:
        from hermes_cli.plugins import get_plugin_manager as _get_pm
        _mgr = _get_pm()

        def _on_post_llm_call(**kwargs):
            history = kwargs.get("conversation_history")
            if not history:
                return
            active_engine = kwargs.get("context_compressor")
            if not (
                active_engine is not None
                and getattr(active_engine, "name", None) == "lcm"
                and hasattr(active_engine, "ingest")
            ):
                active_engine = None

            session_id = str(kwargs.get("session_id") or "")
            conversation_id = str(
                kwargs.get("conversation_id")
                or kwargs.get("gateway_session_key")
                or ""
            )
            platform = str(kwargs.get("platform") or "")

            if active_engine is None:
                active_engine = resolve_active_lcm_engine(
                    session_id=session_id,
                    conversation_id=conversation_id,
                    hermes_home=hermes_home,
                )

            try:
                if active_engine is None:
                    if session_id:
                        _store_without_engine(session_id, history, hermes_home,
                                              platform=platform, conversation_id=conversation_id)
                    return
                # Session identity is authoritative for rebinding. Older hosts
                # can deliver stale lane metadata alongside the correct active
                # session id; rebinding a clone on conversation_id mismatch
                # alone would move it away from the runtime it is serving.
                _ensure_engine_bound_to_session(
                    active_engine,
                    session_id,
                    platform=platform,
                    conversation_id=conversation_id,
                )
                active_engine.ingest(history)
            except Exception as exc:
                # Without an engine nothing stores the turn later, unless one comes back while the history is whole.
                level = logging.WARNING if active_engine is None else logging.DEBUG
                logger.log(level, "LCM post_llm_call ingest error: session=%s: %s", session_id, exc)

        setattr(_on_post_llm_call, "_lcm_ingest_hook", True)
        hooks = _mgr._hooks.setdefault("post_llm_call", [])
        hooks[:] = [h for h in hooks if not getattr(h, "_lcm_ingest_hook", False)] + [_on_post_llm_call]
        logger.debug("LCM registered post_llm_call hook for per-turn ingest")
    except Exception as exc:
        logger.debug("LCM could not register post_llm_call hook: %s", exc)

    logger.info("LCM plugin loaded — lossless context management active")
