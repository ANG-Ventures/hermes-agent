"""Claude Duet dollar receipts for Blackbox (t_2fd76742).

The duet-provider shim (ANG-Ventures/claude-pool duet_provider.py ``_answer`` / ``sse``) reports
``usage`` as ``len(content) // 4`` with ``prompt_tokens`` 0, and the turn's real spend as the
``x-duet-spent-usd`` header next to the receipt identity ``x-duet-seat`` / ``x-duet-channel`` /
``x-duet-message`` (``id`` = ``chatcmpl-<message>``), plus ``x-duet-repeat: 1`` on a cached replay.

Contract: the exact pair claude-duet/duet is priced from a valid receipt only (status ``actual``, or
``estimated`` for a native-transport amount; no per-class split); a missing / malformed / zero / negative / unbound / replayed receipt leaves the call
UNKNOWN (never $0); one receipt identity is counted once; every other route prices as before.
Offline: the transport tests run the real openai SDK against a loopback stand-in of the shim.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent import duet_receipt as dr
from plugins.blackbox.cost import compute_turn_cost

MSG = "cmsg_01WutQRCXPuYyJQPRvCVaVi1QsdfoT1Ti2LZTuKbocdcu1"
CHAN = "chan_01WutQRCXPuYyJQPRvCVaVi1"
MSG2 = "cmsg_01TTZZPMakK88bqqMvYA8eeDALhzBXsFeopKkb1FVpoXrG"
CHAN2 = "chan_01TTZZPMakK88bqqMvYA8eeD"
# t_21b1116c: the first turn on the native transport (20261222_112406_b7fff6): the message is the event's UUID, and its
# second answer was streamed, so its head named no message and no spend
NCHAN = "chan_01Kd1dcLa66rxZf4GeVxpvCH"
NMSG = "3c1ec8c0-5ffe-5a6f-b648-2b965933a9a0"
NMSG2 = "b2d5c1de-90a1-5c6e-8f10-6a3c2e1d4f77"


def _headers(spent="1.1737", seat="sub-vps-14", channel=CHAN, message=MSG, repeat=None):
    h = {dr.SPENT: spent, dr.SEAT: seat, dr.CHANNEL: channel, dr.MESSAGE: message}
    if repeat is not None:
        h[dr.REPEAT] = repeat
    return {k: v for k, v in h.items() if v is not None}


def _rid(message=MSG):
    return "chatcmpl-" + message


def _call(receipt=..., output_tokens=3, provider="claude-duet", model="duet"):
    """A Blackbox turn call as the loop records it for a duet response (prompt 0, output len//4)."""
    c = {"provider": provider, "model": model, "base_url": "http://127.0.0.1:18824/v1",
         "input_tokens": 0, "output_tokens": output_tokens, "cache_read_tokens": 0,
         "cache_write_tokens": 0, "reasoning_tokens": 0}
    if receipt is not ...:
        c["duet_receipt"] = receipt
    return c


# ----------------------------------------------------------------------------------------- parse
@pytest.mark.parametrize("headers,rid,reason", [
    (None, _rid(), "no_headers"),
    (_headers(spent=""), _rid(), "spent_missing"),          # the shim sends "" when spentUsd is None
    (_headers(spent="abc"), _rid(), "spent_invalid"),
    (_headers(spent="NaN"), _rid(), "spent_invalid"),
    (_headers(spent="-0.5"), _rid(), "spent_negative"),
    (_headers(spent="0.0000"), _rid(), "spent_zero"),
    (_headers(spent="1e1000000"), _rid(), "spent_out_of_range"),   # Prism dd14040c5ab4: overflowed the sum
    (_headers(spent="1000.01"), _rid(), "spent_out_of_range"),
    (_headers(spent="1e-400"), _rid(), "spent_out_of_range"),      # float() is 0.0: would store $0
    (_headers(message="cmsg_other"), _rid(), "identity_mismatch"),   # headers of another body
    (_headers(channel="room-1"), _rid(), "identity_invalid"),
    (_headers(message="stream-1"), _rid("stream-1"), "identity_invalid"),
    (_headers(message=NMSG[:-1]), _rid(NMSG[:-1]), "identity_invalid"),
    (_headers(message=NMSG), _rid(NMSG2), "identity_mismatch"),
    (_headers(seat=""), _rid(), "identity_invalid"),
    (_headers(repeat="yes"), _rid(), "repeat_invalid"),
    (_headers(repeat="1"), _rid(), "repeat"),
])
def test_only_a_well_formed_bound_positive_receipt_is_accepted(headers, rid, reason):
    good = dr.parse(_headers(), _rid())
    assert good["ok"] and (good["spent_usd"], good["seat"], good["channel"], good["message"]) == (
        "1.1737", "sub-vps-14", CHAN, MSG) and good["source"] == "x-duet-spent-usd"
    r = dr.parse(headers, rid)
    assert r["ok"] is False and r["reason"] == reason


@pytest.mark.parametrize("message", [NMSG, NMSG.replace("-", "")])
def test_a_native_transport_receipt_is_accepted_and_counted_once(message):
    one = dr.parse(_headers(spent="1.1977", channel=NCHAN, message=message), _rid(message))
    assert one["ok"] and (one["message"], one["spent_usd"]) == (message, "1.1977")
    two = dr.parse(_headers(spent="0.0567", channel=NCHAN, message=NMSG2), _rid(NMSG2))
    replay = dr.parse(_headers(spent="1.1977", channel=NCHAN, message=message, repeat="1"), _rid(message))
    for calls in ([one, two], [one, dict(one), two, replay]):
        assert compute_turn_cost("opus-t", "claude-duet", None, [_call(r, model="opus-t") for r in calls])[:2] == (
            pytest.approx(1.2544), "estimated")


# t_14b3878d (owner ruling 2026-12-22): the shim computes a native-transport amount (Duet's session cost x 0.77); no
# receipt of the vendor has it, so it is recorded as derived, with the ratio, and never labelled actual.
NATIVE = _headers(spent="1.2228", channel=NCHAN, message=NMSG)


def test_a_native_amount_is_recorded_as_derived_with_its_ratio():
    native, room = dr.parse(NATIVE, _rid(NMSG)), dr.parse(_headers(), _rid())
    assert (native["basis"], native["ratio"]) == ("derived", "0.77")
    assert (room["basis"], room["ratio"]) == ("actual", None)
    refused = dr.parse(dict(NATIVE, **{dr.SPENT: ""}), _rid(NMSG))
    assert (refused["ok"], refused["basis"], refused["ratio"]) == (False, None, None)   # no amount, nothing to label


def test_a_turn_with_any_native_amount_is_never_actual():
    native, room = dr.parse(NATIVE, _rid(NMSG)), dr.parse(_headers(), _rid())
    refused = dr.parse(dict(NATIVE, **{dr.SPENT: ""}), _rid(NMSG))
    for receipts, status in [([native], "estimated"), ([room], "actual"), ([room, native], "estimated"),
                             ([native, room], "estimated"), ([native, refused], "partial"), ([refused], "unknown")]:
        assert compute_turn_cost("opus-t", "claude-duet", None, [_call(r) for r in receipts])[1] == status


# t_dc7b6a1d: a step whose Duet turn is still open has no amount yet (x-duet-spent-basis: turn); the turn's final
# receipt has it all.
def _step(n, spent="", basis="turn", **kw):
    msg = "%032x" % n
    return dr.parse(dict(_headers(spent=spent, channel=kw.pop("channel", NCHAN), message=msg, **kw),
                         **({dr.BASIS: basis} if basis else {})), _rid(msg))


def test_steps_carried_by_the_turns_final_receipt_leave_it_estimated():
    def cost(*receipts):
        return compute_turn_cost("opus-t", "claude-duet", None, [_call(r) for r in receipts])[:2]

    steps, final = [_step(n) for n in range(10)], _step(99, "9.3027", "session")
    assert {(r["ok"], r["reason"], r["spent_usd"]) for r in steps} == {(False, dr.CARRIED, None)} and final["ok"]
    assert cost(*steps, final) == (pytest.approx(9.3027), "estimated")
    assert cost(*steps) == (None, "unknown")
    # only a later receipt of the same seat and channel carries them
    assert cost(*steps, _step(99, "9.3027", "session", seat="sub-vps-2")) == (pytest.approx(9.3027), "partial")
    assert cost(*steps, _step(99, "9.3027", "session", channel=CHAN2)) == (pytest.approx(9.3027), "partial")
    assert cost(*steps, final, _step(100)) == (pytest.approx(9.3027), "partial")   # the next Duet turn, cut off
    # a final without a valid amount carries nothing; one from a shim without the header is read as before
    assert cost(*steps, _step(99, "", "unknown")) == cost(*steps, _step(99, "0.0", "session")) == (None, "unknown")
    assert cost(*steps, final, _step(99, "1.5", "session")) == (None, "unknown")   # disputed
    assert _step(1, basis=None)["reason"] == _step(1, basis="unknown")["reason"] == "spent_missing"
    assert cost(_step(1, basis=None), final) == (pytest.approx(9.3027), "partial")


def _duet_turn(store, tid, receipts, cost, status, **kw):
    _seed(store, tid, "claude-duet", "opus-t", platform="discord", chat_id="c1", cost_usd=cost, cost_status=status,
          cost_receipts=receipts, **kw)


def test_every_printer_shows_a_native_amount_as_an_estimate(store, monkeypatch):
    from plugins.blackbox import card, commands
    from plugins.blackbox.last_turn import render_last_turn_record

    monkeypatch.setattr(commands, "store", store)
    monkeypatch.setattr(commands, "_current_channel", lambda: ("discord", "c1"))
    monkeypatch.setattr(card, "_configured_threshold", lambda: 5.0)
    now = time.time()
    room, native = dr.parse(_headers(), _rid()), dr.parse(NATIVE, _rid(NMSG))
    before = {k: v for k, v in native.items() if k not in ("basis", "ratio")}   # recorded before the label existed
    by_hand = dict(before, message=None, backfilled="shim log")   # turn 20261222_112406_b7fff6, backfilled by hand

    def last():
        return next(ln for ln in render_last_turn_record(store.get_last_turn("discord", "c1")) if "Turn Cost" in ln)

    _duet_turn(store, "room", [room], 1.1737, "actual", ts_end=now - 9)
    assert last() == "• Turn Cost: $1.17 (actual)" and "• Turn Cost: $1.17\n" in commands.handle_cost("")
    assert "estimate" not in commands.handle_cost("session") + commands.handle_cost("top")
    for n, (receipt, status, shown) in enumerate([(native, "estimated", "estimated"), (before, "actual", "estimated"),
                                                  (by_hand, "actual", "estimated"),
                                                  (native, "partial", "partial, estimated")]):
        _duet_turn(store, "n%d" % n, [receipt], 1.2228, status, ts_end=now - 5 + n)
        assert last() == "• Turn Cost: $1.22 (%s)" % shown
        assert "• Turn Cost: $1.22 (estimated)\n" in commands.handle_cost("")
    assert commands.handle_cost("top").count("$1.2228 (estimated)") == 4
    session = commands.handle_cost("session")
    assert "over 5 turns" in session and "includes 4 Duet turn(s) whose amount is an estimate" in session
    # two different amounts for one message: the turn has no amount, so there is none to call an estimate
    clash = [native, dict(native, spent_usd="9")]
    _duet_turn(store, "clash", clash, None, "unknown", ts_end=now)
    assert last() == "• Turn Cost: n/a (unknown)" and "• Turn Cost: n/a\n" in commands.handle_cost("")
    assert "includes 4 Duet" in commands.handle_cost("session")


# ----------------------------------------------------------------------------------------- pricing
def test_duet_turns_are_priced_from_receipt_dollars_counted_once_and_never_zero():
    none4 = {"uncached": None, "cache_read": None, "cache_write": None, "output": None}
    one = dr.parse(_headers(), _rid())
    other = dr.parse(_headers(spent="1.1127", seat="sub-vps-3", channel=CHAN2, message=MSG2), _rid(MSG2))
    replay = dr.parse(_headers(repeat="1"), _rid())

    def cost(*receipts, out=3):
        return compute_turn_cost("duet", "claude-duet", None, [_call(r, output_tokens=out) for r in receipts])

    # dollars, not tokens; no per-class split
    assert cost(one) == (pytest.approx(1.1737), "actual", none4)
    # no / refused receipt: unknown, also when the len//4 estimate is 0 (base priced that $0)
    for bad in (..., None, dr.parse(_headers(spent=""), _rid()), dr.parse(_headers(spent="0"), _rid())):
        for out in (0, 3):
            assert cost(bad, out=out) == (None, "unknown", none4)
    # several calls: distinct receipts sum; one identity (or its replay) counts once
    assert cost(one, other)[:2] == (pytest.approx(2.2864), "actual")
    assert cost(one, dict(one))[:2] == (pytest.approx(1.1737), "actual")
    assert cost(one, replay)[:2] == (pytest.approx(1.1737), "actual")
    # a replay alone may be counted elsewhere; conflicting amounts for one identity are ambiguous
    assert cost(replay)[:2] == (None, "unknown")
    # a disputed identity adds nothing, in either call order (Prism 2b895743f3e9)
    clash = dr.parse(_headers(spent="2.5"), _rid())
    assert cost(one, clash)[:2] == cost(clash, one)[:2] == (None, "unknown")
    assert cost(one, clash, replay)[:2] == (None, "unknown")
    assert cost(other, one, clash)[:2] == cost(clash, other, one)[:2] == (pytest.approx(1.1127), "partial")
    assert cost(one, dr.parse({}, _rid(MSG2)))[:2] == (pytest.approx(1.1737), "partial")


def test_other_routes_price_exactly_as_before():
    stray = dr.parse(_headers(), _rid())
    for provider, model, out in [("duet", "duet", 0), ("anthropic", "claude-haiku-5-5", 1000),
                                 # look-alike model names on other Claude lanes (t_6c5b3efc)
                                 ("claude-apr", "fable-t", 0), ("claude-alr", "opus-t", 0),
                                 ("claude-apr", "claude-duet/fable-t", 0), ("claude-alr", "duet", 0)]:
        plain = _call(output_tokens=out, provider=provider, model=model)
        tagged = dict(plain, duet_receipt=stray)
        assert not dr.is_duet_route(provider)
        assert compute_turn_cost(model, provider, None, [tagged]) == compute_turn_cost(
            model, provider, None, [plain])
        # the zero-token fast path still holds off the claude-duet provider
        if out == 0:
            assert compute_turn_cost(model, provider, None, [plain])[1] == "priced_zero"


# Every model the claude-duet provider serves (duet_provider.py DEFAULT_MODELS "duet,opus-t,fable-t", widened by
# DUET_PROVIDER_MODELS) is dollar-billed with a len//4 token estimate: the route is the provider (t_6c5b3efc).
DUET_MODELS = ["fable-t", "opus-t", "duet", "claude-duet/fable-t", "claude-duet/opus-t", "some-future-pick"]


@pytest.mark.parametrize("model", DUET_MODELS)
def test_every_claude_duet_model_takes_the_receipt_path(model):
    none4 = {"uncached": None, "cache_read": None, "cache_write": None, "output": None}
    assert dr.is_duet_route("claude-duet") and dr.is_duet_route("Claude-Duet")
    resp = dr.stamp(SimpleNamespace(id=_rid()), _headers(spent="2.3462"))
    rec = dr.receipt_for_response(resp, "claude-duet", model)
    assert rec["ok"] and rec["spent_usd"] == "2.3462"

    def cost(*receipts, out=8):
        return compute_turn_cost(model, "claude-duet", None,
                                 [_call(r, output_tokens=out, model=model) for r in receipts])

    assert cost(rec) == (pytest.approx(2.3462), "actual", none4)
    # a replay of the same turn is not counted twice
    replay = dr.parse(_headers(spent="2.3462", repeat="1"), _rid())
    assert cost(rec, replay)[:2] == (pytest.approx(2.3462), "actual")
    assert cost(replay)[:2] == (None, "unknown")
    # missing, empty or malformed spend, or no receipt at all: unknown, never $0, never a token price
    for bad in (..., None, dr.parse({}, _rid()), dr.parse(_headers(spent=""), _rid()),
                dr.parse(_headers(spent="abc"), _rid()), dr.parse(_headers(spent="0"), _rid())):
        for out in (0, 8):
            assert cost(bad, out=out) == (None, "unknown", none4)
    # the turn row keeps the receipt (provenance) for every served model
    assert dr.turn_receipts([_call(rec, model=model)], model, "claude-duet") == [rec]


@pytest.mark.parametrize("model", DUET_MODELS)
def test_reprice_skips_every_claude_duet_model(store, model):
    _seed(store, "d0", "claude-duet", model)
    _seed(store, "d8", "claude-duet", model, o=8)
    res = store.reprice_unpriced(_pricing, apply=True)
    assert res == {"scanned": 2, "repriced": 0, "zeroed": 0, "still_unknown": 2}
    assert store.get_turn("d0")["cost_usd"] is None and store.get_turn("d8")["cost_usd"] is None


# ----------------------------------------------------------------------------------------- reprice
@pytest.fixture
def store(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import plugins.blackbox.store as store_mod
    importlib.reload(store_mod)
    return store_mod


def _seed(store, turn_id, provider, model, o=0, **kw):
    from plugins.blackbox.record import TurnRecord

    store.insert_turn(TurnRecord(turn_id=turn_id, provider=provider, model=model, output_tokens=o, **kw))


def _pricing(model, provider, tok):
    return compute_turn_cost(model, provider, None, [dict(tok)])


def test_reprice_never_zeroes_or_token_prices_a_duet_row(store):
    _seed(store, "d0", "claude-duet", "duet")             # 0 estimated tokens: not a $0 turn
    _seed(store, "d3", "claude-duet", "duet", o=3)
    _seed(store, "z1", "copilot-acp", "claude-opus-4-8")  # control: still healed to priced_zero
    res = store.reprice_unpriced(_pricing, apply=True)
    assert res == {"scanned": 3, "repriced": 0, "zeroed": 1, "still_unknown": 2}
    assert store.get_turn("d0")["cost_usd"] is None and store.get_turn("d3")["cost_usd"] is None


@pytest.mark.parametrize("apply", [False, True])
def test_reprice_skips_a_mixed_turn_with_duet_evidence_whatever_its_outer_label(store, apply):
    """Prism 0b3e17558824: a turn whose outer route is not duet but which made a duet call (receipt refused
    or missing) is unknown because of that call; its stored tokens must not price it, nor zero it."""
    refused = [dr.parse({}, _rid())]
    missing = [{"ok": False, "reason": "no_receipt", "source": dr.SOURCE}]
    _seed(store, "m1", "anthropic", "claude-haiku-5-5", o=1000, cost_receipts=refused)  # priceable outer
    _seed(store, "m0", "copilot-acp", "claude-opus-4-8", cost_receipts=missing)        # zero-token outer
    _seed(store, "p1", "anthropic", "claude-haiku-5-5", o=1000)               # controls: no duet evidence
    _seed(store, "z1", "copilot-acp", "claude-opus-4-8")
    res = store.reprice_unpriced(_pricing, apply=apply)
    assert res == {"scanned": 4, "repriced": 1, "zeroed": 1, "still_unknown": 2}
    assert store.get_turn("m1")["cost_usd"] is None and store.get_turn("m0")["cost_usd"] is None
    healed = {t: store.get_turn(t)["cost_status"] for t in ("p1", "z1")}
    assert healed == ({"p1": "estimated", "z1": "priced_zero"} if apply else {"p1": "unknown", "z1": "unknown"})


def test_reprice_apply_does_not_overwrite_a_row_whose_duet_evidence_arrived_after_the_read(store):
    import sqlite3

    _seed(store, "race", "anthropic", "claude-haiku-5-5", o=1000)

    def pricing_and_late_evidence(model, provider, tok):
        with sqlite3.connect(str(store._db_path())) as c:
            c.execute("UPDATE turns SET cost_receipts_json=? WHERE turn_id='race'",
                      (json.dumps([dr.parse({}, _rid())]),))
        return _pricing(model, provider, tok)

    store.reprice_unpriced(pricing_and_late_evidence, apply=True)
    assert store.get_turn("race")["cost_usd"] is None


def test_turn_row_carries_the_price_and_its_receipts(store):
    """The Blackbox record a duet turn writes: priced from the receipt, receipts persisted (refusals too)."""
    import plugins.blackbox as bb

    good, refused = dr.parse(_headers(), _rid()), dr.parse({}, _rid(MSG2))
    for tid, provider, model, calls in [
            ("r1", "claude-duet", "duet", [_call(good)]),
            ("r2", "claude-duet", "duet", [_call(good), _call(refused)]),
            ("r3", "anthropic", "claude-haiku-5-5", [_call(output_tokens=9, provider="anthropic",
                                                          model="claude-haiku-5-5")])]:
        rec = bb._build_record(session_id="s-" + tid, interrupted=False, model=model, platform="cli",
                               provider=provider, user_message="", final_response="",
                               turn_usage={"calls": calls}, cfg={}, kwargs={"turn_id": tid})
        store.insert_turn(rec)
    r1, r2, r3 = (store.get_turn(t) for t in ("r1", "r2", "r3"))
    assert (r1["cost_status"], r1["cost_usd"]) == ("actual", pytest.approx(1.1737))
    assert json.loads(r1["cost_receipts_json"]) == [good]
    assert (r2["cost_status"], r2["cost_usd"]) == ("partial", pytest.approx(1.1737))
    assert [r["reason"] for r in json.loads(r2["cost_receipts_json"])] == [None, "no_headers"]
    assert r3["cost_receipts_json"] is None and r3["cost_status"] == "estimated"


# ----------------------------------------------------------------------------------------- accounting
def _agent(tmp_path, monkeypatch, provider="claude-duet", model="duet"):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from run_agent import AIAgent

    a = AIAgent(api_key="k", base_url="http://127.0.0.1:18824/v1", provider=provider,
                api_mode="chat_completions", model=model, session_id="t", platform="cli", quiet_mode=True,
                skip_context_files=True, skip_memory=True, save_trajectories=False, enabled_toolsets=["file"])
    a.context_compressor.context_length = 64_000
    return a


def _completion(message=MSG, content="ok."):
    from openai._models import construct_type
    from openai.types.chat import ChatCompletion

    return construct_type(type_=ChatCompletion, value={
        "id": "chatcmpl-" + message, "object": "chat.completion", "created": 1, "model": "duet",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": len(content) // 4,
                  "total_tokens": len(content) // 4}})


def test_accepted_and_rejected_responses_carry_their_receipts(tmp_path, monkeypatch):
    from agent import conversation_loop, turn_usage

    a = _agent(tmp_path, monkeypatch)
    try:
        calls: list = []
        rejected = dr.stamp(_completion(MSG2), _headers(spent="1.1127", seat="sub-vps-3", channel=CHAN2,
                                                        message=MSG2))
        conversation_loop._account_unaccepted_billed_call(
            a, {"response": rejected, "provider": "claude-duet", "model": "duet", "base_url": "",
                "api_mode": "chat_completions", "turn_id": "T"}, calls, "T")
        accepted = dr.stamp(_completion(), _headers())
        turn_usage.record_response_usage(a, accepted, messages=[{"role": "user", "content": "go"}],
                                         api_call_count=1, api_duration=1.0, compression_attempts=0,
                                         max_compression_attempts=3, turn_calls=calls)
    finally:
        a.close()
    assert [c["duet_receipt"]["message"] for c in calls] == [MSG2, MSG]
    assert all(c["duet_receipt"]["ok"] for c in calls)
    assert compute_turn_cost("duet", "claude-duet", None, calls)[:2] == (pytest.approx(2.2864), "actual")


def _session_usage(**over):
    return {"input_tokens": 2, "output_tokens": 85, "cache_read_tokens": 112412, "cache_write_tokens": 209919,
            "cost_usd": 1.703542, **over}


def test_session_counts_ride_the_receipt_and_change_no_price():
    """t_c3c8b86f: the shim's usage.duet_session reaches turns.cost_receipts_json through the SDK's own type."""
    from openai._models import construct_type
    from openai.types.chat import ChatCompletion

    doc = _completion().model_dump()
    doc["usage"]["duet_session"] = _session_usage()
    resp = dr.stamp(construct_type(type_=ChatCompletion, value=doc), _headers())
    rec = dr.receipt_for_response(resp, "claude-duet", "opus-t")
    assert rec["session"] == {"input_tokens": 2, "cache_read_tokens": 112412, "cache_write_tokens": 209919}
    assert dr.turn_receipts([_call(rec)], "opus-t", "claude-duet")[0]["session"] == rec["session"]
    plain = dr.receipt_for_response(dr.stamp(_completion(), _headers()), "claude-duet", "opus-t")
    assert "session" not in plain and plain == {k: v for k, v in rec.items() if k != "session"}
    assert compute_turn_cost("opus-t", "claude-duet", None, [_call(rec)]) == \
        compute_turn_cost("opus-t", "claude-duet", None, [_call(plain)])


@pytest.mark.parametrize("raw", [None, "x", {}, _session_usage(cache_read_tokens=None), _session_usage(input_tokens=-1),
                                 _session_usage(cache_write_tokens=True)])
def test_malformed_session_counts_are_absent_never_zero(raw):
    assert dr.session_counts({"duet_session": raw}) is None


@pytest.mark.parametrize("model", ["fable-t", "opus-t"])
def test_seat_pick_models_record_their_receipt(tmp_path, monkeypatch, model):
    """t_6c5b3efc: the four 2026-12-21 fable-t / opus-t turns recorded no receipt; the call row must carry it."""
    from agent import turn_usage

    a = _agent(tmp_path, monkeypatch, model=model)
    try:
        calls: list = []
        turn_usage.record_response_usage(a, dr.stamp(_completion(content="x" * 32), _headers(spent="2.3462")),
                                         messages=[{"role": "user", "content": "go"}], api_call_count=1,
                                         api_duration=1.0, compression_attempts=0, max_compression_attempts=3,
                                         turn_calls=calls)
    finally:
        a.close()
    assert calls[0]["duet_receipt"]["ok"] and calls[0]["duet_receipt"]["spent_usd"] == "2.3462"
    assert compute_turn_cost(model, "claude-duet", None, calls)[:2] == (pytest.approx(2.3462), "actual")


@pytest.mark.parametrize("provider,model", [("anthropic", "claude-haiku-5-5"), ("claude-apr", "fable-t"),
                                            ("claude-alr", "opus-t")])
def test_other_provider_calls_carry_no_receipt_key(tmp_path, monkeypatch, provider, model):
    from agent import turn_usage

    a = _agent(tmp_path, monkeypatch, provider=provider, model=model)
    try:
        calls: list = []
        turn_usage.record_response_usage(a, dr.stamp(_completion(), _headers()),
                                         messages=[{"role": "user", "content": "go"}], api_call_count=1,
                                         api_duration=1.0, compression_attempts=0, max_compression_attempts=3,
                                         turn_calls=calls)
    finally:
        a.close()
    assert "duet_receipt" not in calls[0]


# ----------------------------------------------------------------------------------------- transport
class _Shim(BaseHTTPRequestHandler):
    """Loopback stand-in for duet_provider.py: same body, SSE framing and x-duet-* headers."""
    spent = "1.1737"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        content = "ok."
        doc = {"id": "chatcmpl-" + MSG, "object": "chat.completion", "created": 1, "model": body["model"],
               "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        hdr = {"x-duet-seat": "sub-vps-14", "x-duet-channel": CHAN, "x-duet-message": MSG,
               "x-duet-spent-usd": self.spent}
        if body.get("stream"):
            base = {"id": doc["id"], "object": "chat.completion.chunk", "created": 1, "model": doc["model"]}
            events = [dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": content},
                                           "finish_reason": None}]),
                      dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
                      dict(base, choices=[], usage=doc["usage"])]
            out = "".join("data: %s\n\n" % json.dumps(e) for e in events).encode() + b"data: [DONE]\n\n"
            ctype = "text/event-stream"
        else:
            out, ctype = json.dumps(doc).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        for k, v in hdr.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def shim():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Shim)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:%d/v1" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def _client(url):
    import openai

    return openai.OpenAI(base_url=url, api_key="placeholder", max_retries=0, timeout=10)


@pytest.mark.parametrize("provider,expect", [("claude-duet", True), ("openrouter", False)])
def test_nonstreaming_response_keeps_the_receipt_headers(shim, provider, expect):
    from agent import chat_completion_helpers as cch

    agent = SimpleNamespace(provider=provider, api_mode="chat_completions")
    resp = cch._dispatch_nonstreaming_api_request(
        agent, {"model": "duet", "messages": [{"role": "user", "content": "hi"}]},
        make_client=lambda *a, **k: _client(shim))
    assert hasattr(resp, "duet_headers") is expect
    if expect:
        r = dr.receipt_for_response(resp, provider, "duet")
        assert r["ok"] and r["spent_usd"] == "1.1737" and r["message"] == MSG


@pytest.mark.parametrize("provider,expect", [("claude-duet", True), ("openrouter", False)])
def test_streaming_response_keeps_the_receipt_headers(shim, tmp_path, monkeypatch, provider, expect):
    from unittest.mock import patch

    a = _agent(tmp_path, monkeypatch, provider=provider)
    try:
        with patch("run_agent.AIAgent._create_request_openai_client", return_value=_client(shim)), \
                patch("run_agent.AIAgent._close_request_openai_client"):
            resp = a._interruptible_streaming_api_call(
                {"model": "duet", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        a.close()
    assert resp.id == "chatcmpl-" + MSG
    assert hasattr(resp, "duet_headers") is expect
    if expect:
        r = dr.receipt_for_response(resp, provider, "duet")
        assert r["ok"] and r["spent_usd"] == "1.1737"


def _live_answer(late, head_channel=NCHAN, serving=None):
    """Loopback stand-in for duet_provider.LiveAnswer: the head names the room (and ``serving``, its x-pool-* names), the
    closing chunk has the receipt."""
    class Live(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            base = {"id": "chatcmpl-0123456789abcdef0123456789abcdef", "object": "chat.completion.chunk", "created": 1,
                    "model": "opus-t"}
            events = [dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": "ok."},
                                           "finish_reason": None}])]
            events += [dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            **({"duet_receipt": r} if r else {})) for r in late]
            events.append(dict(base, choices=[], usage={"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}))
            self.send_response(200)
            for k, v in {"Content-Type": "text/event-stream", "x-duet-seat": "sub-vps-14",
                         "x-duet-channel": head_channel, "x-duet-room": "reused", **(serving or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write("".join("data: %s\n\n" % json.dumps(e) for e in events).encode() + b"data: [DONE]\n\n")
    return Live


LATE = _headers(spent="0.0567", channel=NCHAN, message=NMSG2)


@pytest.mark.parametrize("late,head_channel,spent,reason", [
    ([LATE], NCHAN, "0.0567", None),
    ([LATE, dict(LATE, **{dr.SPENT: "9"})], NCHAN, "0.0567", None),        # one receipt per answer: the first
    ([dict(LATE, **{dr.SPENT: ""})], NCHAN, None, "spent_missing"),        # the shim could not tell the spend
    ([dict(LATE, **{dr.SPENT: "", dr.BASIS: "turn"})], NCHAN, None, dr.CARRIED),   # t_dc7b6a1d: text, then a tool call
    ([LATE], CHAN, None, "identity_invalid"),                              # another room's receipt
    ([None], NCHAN, None, "identity_invalid"),                             # a shim from before the closing receipt
])
def test_a_really_streamed_answer_takes_the_receipt_of_its_closing_chunk(tmp_path, monkeypatch, late, head_channel,
                                                                         spent, reason):
    resp = _stream(tmp_path, monkeypatch, _live_answer(late, head_channel))
    r = dr.receipt_for_response(resp, "claude-duet", "opus-t")
    assert resp.choices[0].message.content == "ok." and (r["spent_usd"], r["reason"]) == (spent, reason)
    if spent:
        assert r["ok"] and r["message"] == NMSG2 and resp.id == _rid(NMSG2)


def _stream(tmp_path, monkeypatch, handler):
    """One streamed call of a real agent, over the real SDK, to a loopback shim."""
    from unittest.mock import patch

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    a = _agent(tmp_path, monkeypatch, model="opus-t")
    a._current_turn_id = "turn-1"   # a call outside a turn has no Blackbox row
    try:
        with patch("run_agent.AIAgent._create_request_openai_client",
                   return_value=_client("http://127.0.0.1:%d/v1" % srv.server_address[1])), \
                patch("run_agent.AIAgent._close_request_openai_client"):
            return a._interruptible_streaming_api_call(
                {"model": "opus-t", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        a.close()
        srv.shutdown()
        srv.server_close()


RID, RID2 = "a" * 32, "b" * 32


def _serving(seat=None, rid=RID):
    return {k: v for k, v in {"x-pool-served-by": seat, "x-pool-route-id": rid}.items() if v}


# claude-pool 1087 (t_03b5f14b). A re-ask that moves seats moves the room too, so x-duet-seat / x-duet-channel change
# with the seat; the attempt id is the same on the head and the closing chunk.
MOVED = dict(LATE, **{dr.SEAT: "sub-vps-8", dr.CHANNEL: CHAN2})


@pytest.mark.parametrize("head,late,sub_key,route_id,spent", [
    (_serving("sub-vps-14"), {**LATE, **_serving("sub-vps-14")}, "sub-vps-14", RID, "0.0567"),   # closing agrees
    (_serving(), {**LATE, **_serving("sub-vps-14")}, "sub-vps-14", RID, "0.0567"),               # named after the head
    (_serving("sub-vps-14"), {**MOVED, **_serving("sub-vps-8")}, "sub-vps-8", RID, "0.0567"),    # answered elsewhere
    (_serving(), {**LATE, **_serving()}, None, RID, "0.0567"),            # never named: not "none", not the room's
    (_serving("sub-vps-14"), {**MOVED, **_serving()}, None, RID, "0.0567"),   # re-asked, the new seat never named
    (_serving("sub-vps-14"), LATE, "sub-vps-14", RID, "0.0567"),              # a shim whose closing chunk has no names
    ({}, {**LATE, **_serving("sub-vps-14")}, "sub-vps-14", RID, "0.0567"),                       # only the closing chunk
    (_serving("sub-vps-14"), {**MOVED, **_serving("sub-vps-8", RID2)}, "sub-vps-14", RID, None),  # another attempt's
    (_serving("sub-vps-14"), {**LATE, **_serving("sub-vps-8", RID2)}, "sub-vps-14", RID, None),   # same room, not ours
])
def test_the_closing_chunk_names_the_seat_that_answered(tmp_path, monkeypatch, head, late, sub_key, route_id, spent):
    """The recorded Blackbox call has the closing chunk's seat and attempt id, whatever its head said."""
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    resp = _stream(tmp_path, monkeypatch, _live_answer([late], serving=head))
    (row,) = rows
    assert (row["sub_key"], row["route_id"]) == (sub_key, route_id)
    r = dr.receipt_for_response(resp, "claude-duet", "opus-t")
    assert r["spent_usd"] == spent and (not spent or r["seat"] == late[dr.SEAT])
