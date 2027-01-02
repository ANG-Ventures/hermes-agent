"""Relay prompt-response resolvers: one per prompt kind (exec approval, slash confirm, clarify).

Each runs on the transport read loop (slash confirm: off it, ``carry_out``) with the adapter, the popped prompt
state, the chosen option, the chat id and the ack metadata; acks go through ``adapter._send_lifecycle_ack`` (fire-and-forget).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

logger = logging.getLogger("gateway.relay.adapter")


def prompt_actor(adapter, event) -> dict:
    """Who answers *event*'s prompt press: the clicker, the bot-owning profile's answer policy, and
    whether the connector admitted the clicker (``admitted_authors``)."""
    from gateway.approval_actor import runner_answer_policy
    from gateway.relay.admitted_authors import answer_admitted

    # Identity first: this answer is consumed before handle_message, and without the transport
    # identity the admin lookup read the routed runtime profile instead of the bot-owning one.
    adapter._canonicalize(event.source)
    return {"actor_id": getattr(event.source, "user_id", ""), "admin_ids": runner_answer_policy(event.source),
            "admitted": answer_admitted(event)}


def prompt_refusal(state: dict, actor: dict, option_id: Optional[str] = None) -> Optional[str]:
    """The localized refusal when *actor* (``actor_id`` + ``admin_ids`` + ``admitted``) may not answer
    the pending prompt *state*, else None: the requester / approvers / admins rule of
    ``gateway.approval_actor``."""
    from gateway import approval_actor

    admitted = actor.get("admitted", True)
    session_key = str(state.get("session_key") or "")
    kind = state.get("kind")
    if kind == "exec_approval":
        requester = approval_actor.approval_refusal(session_key, actor["actor_id"], admin_ids=actor["admin_ids"],
                                                    request_id=state.get("request_id"), choice=option_id,
                                                    admitted=admitted)
    elif kind == "slash_confirm":
        requester = approval_actor.slash_confirm_refusal(session_key, str(state.get("confirm_id") or ""),
                                                         actor["actor_id"], admin_ids=actor["admin_ids"],
                                                         admitted=admitted)
    else:
        requester = approval_actor.clarify_refusal(str(state.get("clarify_id") or ""), actor["actor_id"],
                                                   admin_ids=actor["admin_ids"], admitted=admitted)
    return approval_actor.refusal_text(requester) if requester else None


async def resolve_exec_approval(adapter, state, option_id, chat_id, ack_meta) -> None:
    from gateway.relay import adapter as _relay
    from approval.gate import resolve_gateway_approval_card

    choice = option_id if option_id in _relay._EXEC_APPROVAL_LABELS else "deny"
    # The answerer's authority is rechecked against the entry this settles, in the same critical section.
    count = resolve_gateway_approval_card(str(state.get("session_key") or ""), choice, state.get("request_id"),
                                          **(state.get("actor") or {}))
    label = _relay._EXEC_APPROVAL_LABELS[choice] if count else "⌛ Approval expired — no command was waiting."
    # In-channel ack preserves the audit trail the native edit gives (the
    # connector's prompt message can't be edited cross-platform yet).
    adapter._send_lifecycle_ack(chat_id, label, ack_meta)
    if count:
        adapter.resume_typing_for_chat(chat_id)


async def resolve_slash_confirm(adapter, state, option_id, chat_id, ack_meta) -> None:
    from gateway.relay import adapter as _relay
    from approval import slash_confirm as slash_confirm_mod

    choice = option_id if option_id in _relay._SLASH_CONFIRM_LABELS else "cancel"
    result_text = await slash_confirm_mod.resolve(
        str(state.get("session_key") or ""), str(state.get("confirm_id") or ""), choice
    )
    adapter._send_lifecycle_ack(chat_id, _relay._SLASH_CONFIRM_LABELS[choice], ack_meta)
    if result_text:
        adapter._send_lifecycle_ack(chat_id, str(result_text), ack_meta)


async def resolve_clarify(adapter, state, option_id, chat_id, ack_meta) -> None:
    from approval.clarify_gateway import mark_awaiting_text, resolve_gateway_clarify

    clarify_id = str(state.get("clarify_id") or "")
    if option_id == "other":
        mark_awaiting_text(clarify_id)
        adapter._send_lifecycle_ack(chat_id, "✏️ Type your answer:", ack_meta)
        return
    choices = state.get("choices") or []
    try:
        idx = int(option_id[1:]) if option_id.startswith("c") else -1
    except ValueError:
        idx = -1
    if 0 <= idx < len(choices):
        resolve_gateway_clarify(clarify_id, str(choices[idx]))
        adapter._send_lifecycle_ack(chat_id, f"✅ {choices[idx]}", ack_meta)
    else:
        # Unmappable option: flip to text capture (never dead-end a clarify).
        mark_awaiting_text(clarify_id)


def close_prompt(adapter, event, chat_id: str) -> None:
    """Have the answered prompt's buttons switched off, where the connector says it can (``prompt_close``: a
    Discord holder; without it they stayed live after the answer). Off the read loop, as the acks are."""
    message_id = (event.prompt_response or {}).get("prompt_message_id")
    if not message_id or not adapter._descriptor_for_chat(chat_id).supports_op("prompt_close"):
        return
    action = {"op": "prompt_close", "chat_id": chat_id, "message_id": str(message_id),
              "metadata": adapter._with_scope(chat_id, adapter._prompt_reply_metadata(event))}
    task = asyncio.create_task(adapter._gated_op(chat_id, action), name="relay-prompt-close")
    adapter._lifecycle_ack_tasks.add(task)
    task.add_done_callback(adapter._lifecycle_ack_tasks.discard)


# prompt kind -> resolver (order-independent: kinds are distinct keys).
PROMPT_RESOLVERS = {
    "exec_approval": resolve_exec_approval,
    "slash_confirm": resolve_slash_confirm,
    "clarify": resolve_clarify,
}


def press_key(adapter, event, prompt_id: str) -> str:
    """What a press given again is known by. One from a Discord holder names no message of its own."""
    return adapter._inbound_dedupe_key(event) or f"prompt:{prompt_id}"


async def carry_out(adapter, event, prompt_id: str, state: dict, actor: Optional[dict],
                    option_id: str, chat_id: str) -> bool | asyncio.Task:
    """Resolve the prompt *prompt_id*, popped as *state*, with *actor*'s answer: True once that is done, or the
    task that does it."""
    from gateway.relay.inbound_admission import has_session_authority, start_relay_confirm

    kind = state.get("kind")
    resolver = PROMPT_RESOLVERS.get(kind)

    async def resolve() -> None:
        try:
            if resolver is None:
                logger.warning("relay prompt_response with unknown kind %r", kind)
            else:
                # Acks are fire-and-forget: this may be ON the read loop (see
                # _send_lifecycle_ack) and awaiting a send would self-deadlock.
                await resolver(adapter, {**state, "actor": actor}, option_id, chat_id,
                               adapter._prompt_reply_metadata(event))
        except Exception:
            logger.warning("relay prompt_response resolution failed", exc_info=True)

    def unanswered() -> None:
        adapter._pending_prompts[prompt_id] = state
        adapter._resolved_prompts.pop(prompt_id, None)

    if kind == "slash_confirm" and has_session_authority(adapter):
        # Its answer runs the command it was asked for (a /new resets the session, which takes as long as
        # it takes): off the read loop, in the chat's turn. The other kinds only wake who waits.
        return start_relay_confirm(adapter, event, press_key(adapter, event, prompt_id), resolve, unanswered)
    await resolve()
    return True
