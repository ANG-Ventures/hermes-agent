"""Clarify prompt delivery on messaging platforms: send disposition, plain-text fallback, bounded wait.

A native clarify card (Telegram inline keyboard, Slack blocks, …) can fail to render in three ways
the user never sees (#112684): the platform rejects it at once, the send outruns the 15 s
disposition window and only then fails (pool / connect timeouts, a stale-thread retry), or there
is no chat surface at all. Each used to end as a full ``clarify_timeout`` of silence reported as
"the user did not respond". Here every definitive failure of the native card falls back to the
adapter's plain-text ``send_clarify`` (numbered list + text capture), and a card that fails AFTER
the window releases the wait with the delivery notice instead of the inactivity one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

from agent.i18n import t
from gateway import ask_store, owner_reach
from gateway.config import Platform
from gateway.owner_reach import Asked

logger = logging.getLogger(__name__)

UNDELIVERED = "[clarify prompt could not be delivered]"
UNDELIVERED_DECLINED = "[clarify prompt could not be delivered: destination refused]"
# No status adapter (a run whose chat surface is gone).
UNDELIVERED_NO_SURFACE = "[clarify prompt could not be delivered: no chat surface]"

# Seconds a scheduled card send may take before it is classified ``ambiguous`` (possibly posted).
# Also the ONE budget the clarify card's explanation gets, shared by the agent thread and the card:
# a send that never returns (a plugin adapter with no HTTP timeout) must not hold the question back.
SEND_ACK_WINDOW = 15
# ``raw_response`` marker of a card that was not posted because its question was withdrawn
# (cancelled, answered elsewhere, session reset) while it waited for its explanation.
WITHDRAWN = "clarify_withdrawn"

NOBODY_TO_ASK = (
    "nobody can be asked on this platform: the question was not sent. Pick the best choice using your own "
    "judgment, or make the most reasonable assumption you can, and continue.")


def nobody_can_answer(runner) -> bool:
    """True when this turn's platform has no way to answer a question: every webhook / msgraph_webhook
    turn (a send there goes to the route's delivery target, which nobody replies from), and an
    api_server turn with no client attached that could answer it."""
    from approval.context import _NOTIFIER_BLIND_APPROVAL_PLATFORMS, is_api_turn_without_approver
    platform = getattr(getattr(runner._ctx, "source", None), "platform", None)
    name = getattr(platform, "value", platform)
    return name in _NOTIFIER_BLIND_APPROVAL_PLATFORMS or (
        name == "api_server" and is_api_turn_without_approver("session:respond"))


def nobody_to_ask_reply(runner) -> Optional[dict]:
    """clarify_tool's reply when nobody can answer right now, else ``None``. The tool asks on every call,
    before it posts anything or tells observers that a person is being asked."""
    return {"answers": {}, "outcome": "undelivered", "notice": NOBODY_TO_ASK} if nobody_can_answer(runner) else None


def headless_reply(runner, *, finite: bool) -> Optional[dict]:
    """clarify_tool's immediate reply when nobody can answer this turn's question, else ``None``."""
    if finite:
        # `chat -q` / `-z`: the viewer detaches on the first prompt, so nobody can answer.
        # Answer headless at once, as main's _single_query_clarify_callback did in process.
        from gateway.session_finite import finite_clarify_reply
        return finite_clarify_reply()
    return nobody_to_ask_reply(runner)


def has_skip_button(adapter) -> bool:
    """The adapter's own clarify card carries a Skip button, so the question needs no "Reply skip" line."""
    return getattr(adapter, "clarify_has_skip_button", False) is True


def text_fallback_coro(adapter, **send_kwargs):
    """The base numbered-text ``send_clarify`` as a fresh coroutine, or ``None`` when the adapter has
    no native override — its ``send_clarify`` already IS the text path, so retrying it would only
    repeat the failure."""
    from gateway.platforms.base import BasePlatformAdapter

    if not isinstance(adapter, BasePlatformAdapter) \
            or type(adapter).send_clarify is BasePlatformAdapter.send_clarify:
        return None
    # A human-decision prompt: Telegram's "important" mode must push it, not deliver it silently (#132516).
    metadata = {**(send_kwargs.pop("metadata", None) or {}), "is_approval_prompt": True}
    if has_skip_button(adapter):  # plain text has no button, so it says how to skip
        send_kwargs["question"] += f"\n{t('gateway.clarify.skip_hint')}"
    return BasePlatformAdapter.send_clarify(adapter, metadata=metadata, **send_kwargs)


def retire_card(adapter, clarify_id: str, response: str, answered: bool):
    """The coroutine that ends *adapter*'s native card once its wait is over, or None when it keeps no card. Also after an
    answer: one given in another viewer reached no button here. The adapter ignores a card a tap already ended."""
    from approval.clarify_gateway import SKIP_WORD, SKIPPED
    retire = getattr(type(adapter), "retire_clarify_card", None)
    if not callable(retire):
        return None
    notice = (t("gateway.clarify.answered", response=SKIP_WORD if response == SKIPPED else response) if answered
              else t("gateway.clarify.expired"))
    return retire(adapter, clarify_id, notice)


def _abort_for_outcome(outcome: str, *, session_key: str, clarify_mod) -> Optional[str]:
    """Map a send outcome to the abort sentinel (registration torn down) or ``None`` (proceed to wait).

    Only a DEFINITIVE failure tears down the registration; ``ambiguous`` (card may have posted) stays armed
    and proceeds to the bounded wait, whose response timeout covers a lost card."""
    if outcome == "declined":
        # P5(b): a connector DECLINE is MORE definitive than a failure — the
        # destination was authorized and refused, so the card cannot arrive and
        # no late reply can resolve it. Without this branch `declined` fell
        # through to the bounded wait and the agent blocked until
        # clarify_timeout (indefinitely when that is configured non-positive).
        logger.warning(
            "Clarify prompt DECLINED by the connector's egress guard; "
            "clearing registration"
        )
        clarify_mod.clear_session(session_key)
        return UNDELIVERED_DECLINED
    if outcome == "failed":
        # Undeliverable: clear the registration and return the sentinel so the agent falls back, not hangs.
        logger.warning("Clarify send failed definitively; clearing registration")
        clarify_mod.clear_session(session_key)
        return UNDELIVERED
    if outcome == "ambiguous":
        logger.warning(
            "Clarify prompt send timed out — treating as possibly-delivered "
            "(no teardown; the registration stays armed for a late reply)")
    return None


def _clarify_send_disposition(fut, *, session_key: str, clarify_mod) -> Optional[str]:
    """Decide whether a clarify prompt send aborts the wait; returns the abort sentinel or ``None``."""
    from gateway.run import _approval_send_outcome

    return _abort_for_outcome(
        _approval_send_outcome(fut, timeout=SEND_ACK_WINDOW), session_key=session_key, clarify_mod=clarify_mod)


def _clarify_send_then_wait(fut, *, clarify_id: str, session_key: str, clarify_mod,
                            fallback: Optional[Callable[[], Any]] = None) -> tuple[str, bool]:
    """Resolve a clarify prompt: send disposition, plain-text fallback, then the bounded wait.

    ``fallback()`` schedules the plain-text ``send_clarify`` and returns its future (or ``None``);
    it runs when the native card failed definitively — at once, or late, after the ack window —
    and never on a connector DECLINE (re-sending refused content as text is the exfiltration the
    egress guard exists to stop). A card that fails after the window releases the wait with the
    delivery notice, not the inactivity one.

    Returns ``(response, answered)``. ``answered`` is the only signal that a user reply arrived;
    callers must not infer it from the text (a real answer may start with '[' like a sentinel)."""
    from gateway.run import _approval_send_outcome

    outcome = _approval_send_outcome(fut, timeout=SEND_ACK_WINDOW)
    if outcome == "failed" and _withdrawn(fut):
        # Nothing was posted on purpose: no text fallback for a question nobody is waiting on.
        clarify_mod.wait_for_response(clarify_id, timeout=0.01)  # retire the withdrawn entry
        return clarify_mod.CANCELLED, False
    if outcome == "failed" and fallback is not None:
        # The text prompt is the last resort: a late failure of ITS send has nothing to retry.
        fut, fallback = fallback(), None
        # ``None`` = the fallback could not even be scheduled; the card failure already stands,
        # so re-classifying would only log a misleading "no scheduling future".
        if fut is not None:
            outcome = _approval_send_outcome(fut, timeout=SEND_ACK_WINDOW)
        if outcome == "sent":
            logger.info("Clarify card undeliverable; plain-text prompt sent instead (id=%s)", clarify_id)
    abort = _abort_for_outcome(outcome, session_key=session_key, clarify_mod=clarify_mod)
    if abort is not None:
        return abort, False
    late = _LateFailureWatch(fut, clarify_id=clarify_id, session_key=session_key,
                             clarify_mod=clarify_mod, fallback=fallback)
    timeout = clarify_mod.get_clarify_timeout()
    response = clarify_mod.wait_for_response(clarify_id, timeout=float(timeout))
    late.disarm()
    if late.undeliverable:
        return late.undeliverable, False
    if response == clarify_mod.CANCELLED:
        return response, False
    if response is None or response == "":
        return f"[user did not respond within {int(timeout / 60)}m]", False
    return response, True


class _LateFailureWatch:
    """Watch a possibly-delivered card send: when it resolves as a definitive failure after the
    ack window, try the text fallback once, then release the waiter with the delivery notice.

    Callbacks run on the gateway loop thread (the send future completes there); ``clear_session``
    wakes the agent thread blocked in ``wait_for_response`` and ``undeliverable`` (the delivery
    sentinel, or ``None`` while nothing definitive happened) tells it why.
    Armed only while the future is still pending: a sent card needs no watch."""

    def __init__(self, fut, *, clarify_id: str, session_key: str, clarify_mod, fallback) -> None:
        self.undeliverable: Optional[str] = None
        self._armed = False
        self._clarify_id = clarify_id
        self._session_key = session_key
        self._clarify_mod = clarify_mod
        self._fallback = fallback
        # Test doubles hand the runner a bare ``.result()`` object; only a real pending
        # concurrent future can still resolve late.
        done = getattr(fut, "done", None)
        if callable(done) and not done():
            self._armed = True
            fut.add_done_callback(self._on_card_done)

    def disarm(self) -> None:
        self._armed = False

    @staticmethod
    def _outcome(fut) -> str:
        from gateway.run import _approval_send_outcome
        return _approval_send_outcome(fut, timeout=0)

    def _on_card_done(self, fut) -> None:
        if not self._armed:
            return
        outcome = self._outcome(fut)
        if outcome == "sent":
            return
        logger.warning("Clarify card send resolved %s after the ack window (id=%s)", outcome, self._clarify_id)
        if outcome == "ambiguous":
            # Lost ack (``raw_response.ambiguous``): the card may well have posted. Same invariant as
            # ``_abort_for_outcome`` — stay armed for the late button tap, never re-send, never
            # release; the bounded wait's own timeout covers a card that truly never arrived.
            return
        if _withdrawn(fut):
            return  # withdrawn before posting; whoever withdrew it already woke the waiter
        if outcome == "declined":
            # Refused destination: no text retry (see ``_clarify_send_then_wait``), and the notice
            # says so rather than the generic delivery failure.
            self._release(UNDELIVERED_DECLINED)
            return
        fallback_fut = self._fallback() if self._fallback is not None else None
        if fallback_fut is None:
            self._release()
            return
        fallback_fut.add_done_callback(self._on_fallback_done)

    def _on_fallback_done(self, fut) -> None:
        if not self._armed:
            return
        if self._outcome(fut) == "sent":
            logger.info("Clarify card undeliverable; plain-text prompt sent instead (id=%s)", self._clarify_id)
            return
        self._release()

    def _release(self, notice: str = UNDELIVERED) -> None:
        self.undeliverable = notice
        self._clarify_mod.clear_session(self._session_key)


def _withdrawn(fut) -> bool:
    """True when the card send resolved as deliberately not posted (see ``WITHDRAWN``)."""
    done = getattr(fut, "done", None)
    if fut is None or not callable(done) or not done() or fut.cancelled() or fut.exception() is not None:
        return False
    raw = getattr(fut.result(), "raw_response", None)
    return isinstance(raw, dict) and bool(raw.get(WITHDRAWN))


def withdrawn_result():
    from gateway.platforms.base import SendResult
    return SendResult(success=False, error="clarify prompt withdrawn before posting",
                      raw_response={WITHDRAWN: True})


def ask_poster(runner, adapter, questions) -> Callable[[], Any]:
    """The post-delivery callback that puts ``clarify(wait=false)`` questions under the turn's final message."""
    ctx = runner._ctx
    asked = Asked(questions, ctx.session_key)

    async def post() -> None:
        asked._read(questions)  # ``close_asks`` may have taken some out since: he is not reached about those
        poster = runner._status_adapter_now() or adapter
        result = await poster.send_ask(
            ctx._status_chat_id, questions, source=ctx.source, session_key=ctx.session_key,
            metadata=ctx._status_thread_metadata)
        if not result.success:
            logger.warning("Question could not be posted (session=%s): %s", ctx.session_key, result.error)
        # An adapter that posts several messages names one of them, and the questions that one holds.
        held = result.raw_response.get("questions", questions) if isinstance(result.raw_response, dict) else questions
        await asked.posted(ctx.source, result, adapter=poster,
                           exact=all(any(q is h for h in held) for q in questions if q.get("blocking")))
    return post


async def deliver_clarify(runner, entry, send):
    """Await one clarify send (the native card or its numbered-text fallback); a delivered question
    opens its record for viewers and a later owner. Module-level so a turn stand-in needs only
    ``_approval_owner``."""
    result = await send
    if result.success and (text := getattr(runner, "_clarify_context_text", "")):
        runner._clarify_context_text = ""
        runner._publish_execution("message.interim", {"text": text, "already_streamed": False})
    asked = getattr(runner, "_asked", None)
    if asked is not None and asked.questions:
        await asked.posted(runner._ctx.source, result, adapter=runner._status_adapter_now(),
                           clarify_id=getattr(entry, "clarify_id", ""))
    if runner._approval_owner is not None and result.success:
        authority, session_id, generation = runner._approval_owner
        from gateway import local_viewer_events
        authority.register_clarify(session_id, generation, entry,
                                   timeout_s=local_viewer_events.prompt_timeout_s(runner, "clarify"))
    return result


def clarify_card_still_wanted(runner, entry) -> bool:
    """After the card's awaited explanation: False once the run went stale or the question was
    withdrawn meanwhile (cancelled, or cleared by ``/new`` / ``/stop``). An answered question keeps
    posting as before: its waiter returns the answer either way."""
    still_current = getattr(runner._ctx, "_run_still_current", None)
    if callable(still_current) and not still_current():
        return False
    if entry is None:
        return True
    from approval import clarify_gateway
    return not (entry.event.is_set() and entry.response == clarify_gateway.CANCELLED)


def clarify_context_sink(runner) -> Optional[Callable[..., None]]:
    """The ``clarify_context_callback`` for a turn with interim messages off (#102413): prose the model
    wrote in the same message as a ``clarify`` call is what the user is asked to decide on, so it is
    sent before the card. The agent calls this on its own thread before the clarify tool runs, and it
    waits for the send, so the card can never land above its explanation."""
    from gateway.bot_peer_notices import automatic_notices_allowed
    from gateway.run_turn_progress import local_viewer_turn
    if local_viewer_turn(runner):  # a local viewer renders the transcript itself; its adapter sends nothing
        return None
    ctx = runner._ctx

    def send(text: str, *, already_streamed: bool = False) -> None:
        adapter = ctx._status_adapter
        if getattr(getattr(ctx.source, "platform", None), "value", None) == "api_server":
            # The API adapter's send() publishes nothing. ``deliver_clarify`` puts this on the session stream
            # with the question, so a call that is rejected or reaches nobody shows no explanation either.
            runner._clarify_context_text = "" if already_streamed else text
            return
        if (already_streamed or adapter is None or not str(text or "").strip() or not ctx._run_still_current()
                or not automatic_notices_allowed(ctx.source)
                or nobody_can_answer(runner)):  # no question follows, so no explanation of one either
            return
        from agent.redact_cards import mask_reply_text
        from gateway.run import _interim_metadata
        fut = runner._schedule(
            adapter.send(ctx._status_chat_id, mask_reply_text(text),
                         metadata=_interim_metadata(ctx._status_thread_metadata)),
            "clarify context send failed to schedule")
        if fut is None:
            return
        # The card waits for it too, but only for what is left of this one budget.
        runner._clarify_context_send = fut
        runner._clarify_context_deadline = deadline = time.monotonic() + SEND_ACK_WINDOW
        try:
            fut.result(timeout=max(0.0, deadline - time.monotonic()))
        except Exception:
            logger.warning("Clarify context could not be sent before the prompt", exc_info=True)
    return send


async def await_clarify_context(runner) -> None:
    """Hold the clarify card until its explanation's send has finished, within what is left of the
    explanation's ``SEND_ACK_WINDOW`` budget (the agent thread already spent part of it). The card path
    does not take the adapter's text-send lock, so a slow split send would otherwise let the buttons
    land above the rest of the explanation. A send that never returns still lets the card post once
    the budget is spent: the user must always get the question the turn is waiting on."""
    fut, runner._clarify_context_send = getattr(runner, "_clarify_context_send", None), None
    deadline, runner._clarify_context_deadline = getattr(runner, "_clarify_context_deadline", None), None
    if fut is None or fut.done():
        return
    remaining = SEND_ACK_WINDOW if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        logger.warning("Clarify context still sending after %ss; posting the prompt anyway", SEND_ACK_WINDOW)
        return
    try:
        await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(fut)), remaining)
    except TimeoutError:
        logger.warning("Clarify context still sending after %ss; posting the prompt anyway",
                       SEND_ACK_WINDOW)
    except Exception:  # a failed explanation send was already logged; the card still goes
        logger.debug("clarify context send failed before the prompt", exc_info=True)


def _ask_adapter(runner):
    """The adapter of the chat a ``wait=false`` question goes to; None without one (an API client only
    gets the response it asked for)."""
    ctx = runner._ctx
    adapter = runner._status_adapter_now()
    return adapter if ctx.session_key and ctx.source.platform != Platform.API_SERVER else None


def post_ask(runner, questions: list[dict]) -> bool:
    """Post the questions right under this turn's final message. Returns at once; False when there is no
    chat to post to."""
    ctx, adapter = runner._ctx, _ask_adapter(runner)
    if not adapter:
        return False

    queued = list(questions)  # ``close_asks`` takes a question out again until it is posted
    runner._queued_asks = [*getattr(runner, "_queued_asks", ()), queued]

    post = ask_poster(runner, adapter, queued)

    async def _post() -> None:
        runner._queued_asks.remove(queued)
        if queued:
            await post()

    adapter.register_post_delivery_callback(ctx.session_key, _post, generation=ctx.run_generation)
    return True


def close_asks(runner, refs: list[str]) -> Optional[dict]:
    """``clarify(close=[...])``: the asking agent settled or dropped these. None when this turn has no chat, or
    one with nothing to close: no buttons that last and no "Needs you" list."""
    adapter = _ask_adapter(runner)
    if not adapter or not (adapter.asks_have_buttons or ask_store.owner_lane()):
        return None
    owner_reach.close(runner._ctx.session_key, refs)  # first: also for a question whose save failed
    result, changed = ask_store.close(adapter._asks_dir, refs, session_key=runner._ctx.session_key)
    if shown := [record for record in changed if record.get("message_id")]:
        runner._schedule(adapter.redraw_asks(shown), "closed question could not be redrawn")
    for queued in getattr(runner, "_queued_asks", ()):  # asked this turn, not posted yet
        result["closed"] += [q["ref"] for q in queued if q.get("ref") in refs]
        queued[:] = [q for q in queued if q.get("ref") not in refs]
        result["open"] += [{"id": q["ref"], "question": q["question"]} for q in queued if q.get("ref")]
    return result
