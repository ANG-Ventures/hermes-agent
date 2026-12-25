"""LCM rewrites a row's ``content`` for active replay; the host then sends ``api_content`` in its place when
the row carries one. So a rewrite that keeps the old sidecar never reaches the model (t_f8274214).

Every case reads the rows the way the host does (``substitute_api_content``)."""

from types import SimpleNamespace

import pytest

from agent.turn_context import substitute_api_content
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.tokens import count_message_tokens, count_stored_message_tokens
from tests.agent.test_api_content_sidecar import _chat_requests, _text_resp, wire_env  # noqa: F401 (a fixture)
from tests.context_engine.test_lcm_redaction_corpus import _secret_corpus
from tests.fixtures.storage_seed import seed_messages, seed_session

CALL = {"role": "assistant", "content": "", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]}


def _engine(tmp_path, **config):
    engine = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db"), **config), hermes_home=str(tmp_path))
    engine.on_session_start("s1", platform="cli", context_length=200_000)
    return engine


def _sent(rows):
    out = [dict(row) for row in rows]
    for row in out:
        substitute_api_content(row)
    return [row["content"] for row in out]


def _stored(db, sid):
    return [message.as_openai_message() for message in db.messages.read_conversation(sid)]


def _tool(content, sidecar):
    return {"role": "tool", "tool_call_id": "c1", "content": content, "api_content": sidecar}


@pytest.mark.parametrize("role", ["tool", "user"])
def test_a_redacted_row_sends_no_unredacted_text(tmp_path, role):
    secret = _secret_corpus()["github_token"]
    engine = _engine(tmp_path, sensitive_patterns_enabled=True, sensitive_patterns=["all"])
    row = {**_tool(f"token {secret}", f"sent live: token {secret}"), "role": role}
    replay = engine._ingest_messages([{"role": "user", "content": "go"}, CALL, row])
    sent = _sent(replay)[-1]
    assert secret not in str(replay)
    # Redacted, not dropped: the rest of the bytes sent live still replays.
    assert sent.startswith("sent live: token ")
    assert row["api_content"].endswith(secret), "the caller's row was mutated"


@pytest.mark.parametrize("content, sidecar", [
    ("token {}", "sent live: token {}"), ("clean", "sent live: token {}"), ("token {}", None)],
    ids=["both", "sidecar-only", "content-only"])
@pytest.mark.parametrize("role", ["tool", "user"])
def test_a_redacted_token_is_in_no_request_after_a_reload(wire_env, tmp_path, caplog, role, content, sidecar):  # noqa: F811
    """The whole way: stored rows, reload, preflight, the request. The redaction marker is longer than the token,
    so the host must not refuse the redacted transcript for having grown."""
    make_agent, handler, db, sid = wire_env
    secret = _secret_corpus()["github_token"]
    assert len(secret) == 40
    seed_session(db, sid, "discord")
    row = {**_tool(content.format(secret), sidecar and sidecar.format(secret)), "role": role}
    if role == "user":
        del row["tool_call_id"]
    head = [{"role": "user", "content": "go"}, CALL] if role == "tool" else []
    filler = [{"role": "assistant" if i % 2 == 0 else "user", "content": f"filler {i}"} for i in range(121)]
    seed_messages(db, sid, *head, row, *filler)

    for turn in range(2):  # a fresh agent on the reloaded rows each time, as after a restart
        agent = make_agent()
        engine = LCMEngine(config=LCMConfig(
            database_path=str(tmp_path / "lcm.db"), sensitive_patterns_enabled=True, sensitive_patterns=["all"],
        ), hermes_home=str(tmp_path))
        engine.on_session_start(sid, platform="cli", context_length=200_000)
        agent.context_compressor, agent.compression_enabled = engine, True
        handler.captured_requests, handler.response_queue = [], [_text_resp("ok")]
        agent.run_conversation(f"question {turn}", conversation_history=_stored(db, sid))
        [request] = _chat_requests(handler)
        assert "filler 7" in str(request), "the rows were folded away: nothing is proved"
        assert not str(request).count(secret), f"turn {turn} sent the token"
        assert "[LCM sensitive redaction:" in str(request)
        if turn == 0:
            assert engine.last_preflight_reason == "a secret was redacted from the transcript"
        assert not str(_stored(db, sid)).count(secret), "the token is still in the live rows"
    assert "Compression refused" not in caplog.text


def test_a_stubbed_tool_result_sends_the_stub(tmp_path):
    engine = _engine(tmp_path, large_output_externalization_enabled=True,
                     large_output_active_replay_stubbing_enabled=True,
                     large_output_active_replay_stub_threshold_tokens=50)
    big = "line of output\n" * 400
    sent = _sent(engine._ingest_messages([{"role": "user", "content": "go"}, CALL, _tool(big, "STALE " + big)]))[-1]
    assert "Externalized" in sent and "STALE" not in sent


def test_an_ignored_row_sends_its_placeholder(tmp_path):
    engine = _engine(tmp_path)
    # A compiled ignore_message_patterns entry; the real ones need the optional ``regex`` package.
    engine._compiled_ignore_message_patterns = [
        SimpleNamespace(pattern="^NOISE", search=lambda text, timeout: text.startswith("NOISE"))]
    sent = _sent(engine._ingest_messages(
        [{"role": "user", "content": "go"}, CALL, _tool("NOISE from a cron", "STALE NOISE from a cron")]))[-1]
    assert "NOISE" not in sent


def test_an_externalized_raw_payload_sends_its_placeholder(tmp_path):
    engine = _engine(tmp_path, large_output_externalization_enabled=True,
                     large_output_externalization_threshold_chars=1000)
    big = "pasted text " * 400
    sent = _sent(engine._ingest_messages([{"role": "user", "content": big, "api_content": "STALE " + big}]))[-1]
    assert sent.startswith("[Externalized payload: kind=raw_payload;")


def test_bypass_truncation_reaches_the_wire(tmp_path):
    engine = _engine(tmp_path)
    big = "word " * 3000
    capped = engine._trim_bypass_compacted_to_cap([CALL, _tool(big, "sent live " + big)], 120)
    assert capped and sum(len(text) for text in _sent(capped)) < 1000


def test_bypass_truncation_keeps_a_sidecar_that_fits(tmp_path):
    """The spill reference is what was sent; cutting ``content`` must not lose its path."""
    engine = _engine(tmp_path)
    big = "word " * 3000
    for content in (big, "short"):  # two rows: with more, whole tool groups go before anything is cut
        rows = [{**CALL, "content": big}, _tool(content, "saved to: /spill/c1.txt")]
        capped = engine._trim_bypass_compacted_to_cap(rows, 200)
        assert len(capped[0]["content"]) < 1000
        assert _sent(capped)[1] == "saved to: /spill/c1.txt"


def test_bypass_truncation_never_leaves_half_a_spill_path(tmp_path):
    engine = _engine(tmp_path)
    line = "Full output saved to: /cache/spillover/c1.txt"
    sent = f"<persisted-output>\n{line}\n" + "p" * 2000
    end = sent.index(line) + len(line)
    for budget in range(end + 3):
        row = engine._truncate_bypass_row(_tool("word " * 3000, sent), budget, suffix="…")
        assert len(row["api_content"]) <= budget + 1
        found = [part for part in row["api_content"].splitlines() if part.startswith("Full")]
        assert found == ([line] if budget > end else []), budget


@pytest.mark.parametrize("parallel", [False, True])
def test_a_leaf_summary_is_sized_by_the_text_it_reads(tmp_path, monkeypatch, parallel):
    """The summarizer reads ``content``: a short sidecar must not shrink its budget, nor a long one grow it."""
    engine = _engine(tmp_path, parallel_chunks_enabled=parallel, parallel_chunk_tokens=8000)
    seen = []

    def summarize(text, source_tokens, budget, **_):
        seen.append((source_tokens, budget))
        return "summary", 1

    monkeypatch.setattr(engine, "_summarize_leaf_text", summarize)
    results = []
    for sidecar in (None, "spill reference", "word " * 60_000):
        seen.clear()
        chunk = [{"role": "user", "content": "word " * 6000, "api_content": sidecar} for _ in range(3)]
        _, source_tokens, *_ = engine._summarize_leaf_chunk_with_rescue(chunk)
        results.append((source_tokens, sorted(seen)))
    assert results[0][0] > 15_000 and len(results[0][1]) > (1 if parallel else 0)
    assert results[1] == results[0] and results[2] == results[0]


def test_the_token_counter_prices_what_is_sent():
    long, short = "word " * 2000, "spill reference"
    plain = {"role": "tool", "tool_call_id": "c1"}
    for content, sidecar in ((long, short), (short, long)):
        assert count_message_tokens(_tool(content, sidecar)) == count_message_tokens({**plain, "content": sidecar})
        # Rows LCM stores or summarizes itself are priced by the content it reads.
        assert count_stored_message_tokens(_tool(content, sidecar)) == count_message_tokens(
            {**plain, "content": content})
    for ignored in ("", None, ["x"]):  # shapes the host does not substitute
        assert count_message_tokens(_tool(long, ignored)) == count_message_tokens({**plain, "content": long})


def test_two_merged_assistant_rows_send_both_texts():
    """The first row's sidecar replays in place of the merged ``content``: the second row's text never went out."""
    from plugins.context_engine.lcm.engine import _merge_adjacent_assistant_messages

    first = {"role": "assistant", "content": "one", "api_content": "one, as sent"}
    merged = _merge_adjacent_assistant_messages([first, {"role": "assistant", "content": "two"}])
    assert _sent(merged) == ["one, as sent\ntwo"]
    assert first["api_content"] == "one, as sent", "the caller's row was mutated"


def test_a_sidecar_stamped_after_the_row_was_cached_is_sent(tmp_path):
    """Prism 4fd3aaf48231: the host stamps ``api_content`` once the turn has run; the cached replay kept the old one."""
    engine = _engine(tmp_path)
    rows = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "ok"}]
    engine._ingest_messages([dict(row) for row in rows])
    rows[0]["api_content"] = "go\n\n[context added for this turn]"
    assert _sent(engine._ingest_messages([dict(row) for row in rows]))[0] == rows[0]["api_content"]
    rows.append({"role": "user", "content": "more"})
    assert _sent(engine._ingest_messages([dict(row) for row in rows]))[0] == rows[0]["api_content"]


def test_a_late_sidecar_reaches_its_own_row_after_a_merge(tmp_path):
    """The cached replay is matched to the source rows by index. Compaction merges adjacent assistant rows, so
    its list is shorter than the one cached before it; a sidecar stamped then must not land on a neighbour."""
    engine = _engine(tmp_path, fresh_tail_count=6, leaf_chunk_tokens=1, context_threshold=0.01)
    engine._summarize_leaf_text = lambda *args, **kwargs: ("summary", 1)
    old = [{"role": role, "content": f"{role} {i} " + "word " * 400} for i in range(6) for role in ("user", "assistant")]
    tail = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"}, {"role": "user", "content": "next"},
            {"role": "assistant", "content": "done"}, {"role": "user", "content": "last"}]
    before = [{"role": "system", "content": "sys"}, *old, *tail]
    engine._ingest_messages([dict(row) for row in before])
    rows = [dict(row) for row in engine.compress([dict(row) for row in before], current_tokens=150_000)]
    assert "step one\nstep two" in [row["content"] for row in rows], "nothing was merged: nothing is proved"

    for extra in (None, {"role": "assistant", "content": "ok"}):  # the whole-list reuse, then the prefix reuse
        if extra:
            rows.append(extra)
        engine._ingest_messages([dict(row) for row in rows])
        assert len(engine._last_active_replay_messages) == len(engine._last_active_replay_source_sidecars) == len(rows)
        for index, row in enumerate(rows):
            if row["content"] in ("next", "last", "step one\nstep two"):
                row["api_content"] = f"{row['content']} [stamped {index} {bool(extra)}]"
        assert _sent(engine._ingest_messages([dict(row) for row in rows])) == _sent(rows)
