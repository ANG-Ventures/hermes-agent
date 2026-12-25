"""Every MemoryManager fan-out scrubs secrets before a memory provider sees them (#115104).

Providers archive whatever they are handed, so a key echoed into tool output used to land verbatim in the
provider's store. Asserts on absence of the secret, never on a mask format.
"""
import json

import pytest

from agent.memory_manager import MemoryManager
from agent.memory_provider import MemoryProvider

_SECRET = "sk-proj-abc123def456ghi789jkl012"
_LEAK = f"export OPENAI_API_KEY={_SECRET} and Authorization: Bearer opaque0123456789abcdef"
_IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


class _Recorder(MemoryProvider):
    pre_compress_checkpoint_api_version = 2

    def __init__(self):
        self.seen = []

    @property
    def name(self):
        return "recorder"

    def initialize(self, session_id="", **kw): pass
    def is_available(self): return True
    def system_prompt_block(self): return ""
    def get_tool_schemas(self): return [{"name": "rec_tool", "description": "d", "parameters": {"type": "object"}}]
    def prefetch(self, query, *, session_id=""): self.seen.append(query); return ""
    def queue_prefetch(self, query, *, session_id=""): self.seen.append(query)
    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None, **kw): self.seen.append((user_content, assistant_content, messages))
    def handle_tool_call(self, tool_name, args, **kw): self.seen.append(args); return "{}"
    def on_turn_start(self, turn_number, message, **kw): self.seen.append((message, kw))
    def on_session_end(self, messages): self.seen.append(messages)
    def on_pre_compress(self, messages, **kw): self.seen.append(messages); return ""
    def on_delegation(self, task, result, **kw): self.seen.append((task, result))
    def on_memory_write(self, action, target, content, metadata=None): self.seen.append((content, metadata))


def _transcript():
    return [{"role": "user", "content": "read the config"},
            {"role": "tool", "content": f"ov.conf: {_LEAK}"},
            {"role": "user", "content": [{"type": "text", "text": _LEAK}, _IMAGE]},
            {"role": "assistant", "tool_calls": [{"function": {"arguments": f'{{"cmd": "{_LEAK}"}}'}}]}]


_TRANSCRIPT_FANOUTS = {"sync_all", "on_session_end", "on_pre_compress"}
FANOUTS = {
    "sync_all": lambda m, t: m.sync_all(f"user {_LEAK}", f"assistant {_LEAK}", messages=t),
    "prefetch_all": lambda m, t: m.prefetch_all(f"recall {_LEAK}"),
    "queue_prefetch_all": lambda m, t: m.queue_prefetch_all(f"recall {_LEAK}"),
    "handle_tool_call": lambda m, t: m.handle_tool_call("rec_tool", {"q": _LEAK, "nested": [_LEAK]}),
    "on_turn_start": lambda m, t: m.on_turn_start(2, _LEAK, previous_message=_LEAK, author_name="Ada"),
    "on_session_end": lambda m, t: m.on_session_end(t),
    "on_pre_compress": lambda m, t: m.on_pre_compress(t, evidence_messages=t),
    "on_delegation": lambda m, t: m.on_delegation(f"task {_LEAK}", f"result {_LEAK}"),
    "on_memory_write": lambda m, t: m.on_memory_write("add", "memory", _LEAK, metadata={"old_text": _LEAK}),
}


def _manager():
    mgr, provider = MemoryManager(), _Recorder()
    mgr.add_provider(provider)
    return mgr, provider


@pytest.mark.parametrize("fanout", sorted(FANOUTS))
def test_every_provider_fanout_scrubs_secrets_without_touching_the_live_transcript(fanout, monkeypatch):
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    (mgr, provider), transcript = _manager(), _transcript()
    FANOUTS[fanout](mgr, transcript)
    mgr.flush_pending(timeout=5.0)

    assert provider.seen, f"{fanout} never reached the provider"
    seen = repr(provider.seen)
    assert _SECRET not in seen and "opaque0123456789abcdef" not in seen
    if fanout in _TRANSCRIPT_FANOUTS:
        assert "read the config" in seen and repr(_IMAGE) in seen  # clean text and inline media pass through
    assert _SECRET in repr(transcript)  # providers got copies; the agent's own transcript is untouched


def test_scrub_holds_with_redact_secrets_off(monkeypatch):
    # Provider egress follows chat/cron egress: redact_secrets governs local logs, not what leaves the agent.
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
    mgr, provider = _manager()
    mgr.sync_all("hi", _LEAK)
    mgr.flush_pending(timeout=5.0)
    assert _SECRET not in repr(provider.seen)


def test_key_detected_in_a_json_tool_result_is_also_masked_where_the_model_repeats_it_bare():
    # The #115104 incident shape: an opaque (no vendor prefix) key in an ov.conf dump inside a JSON tool result,
    # then echoed by the assistant in prose where no pattern alone could recognise it.
    key = "Ab8RN6Jx2kq9Zs0VwT4yLm3PbQe7HcUfGdA1nX5oIr"
    tool = json.dumps({"output": json.dumps({"embedding": {"api_key": key}, "model": "gemini"})})
    mgr, provider = _manager()
    mgr.sync_all("show my ov.conf", f"Your key is {key}.", messages=[{"role": "tool", "content": tool}])
    mgr.flush_pending(timeout=5.0)
    user, _assistant, messages = provider.seen[0]
    assert key not in repr(provider.seen)
    assert user == "show my ov.conf" and json.loads(json.loads(messages[0]["content"])["output"])["model"] == "gemini"


def test_phone_numbers_reach_the_provider_as_typed_on_save_and_search():
    """Fork contract: contacts are stored in memory on purpose. Only the number is exempt, never the key beside it."""
    phone = "+14155550123"
    text = f"Dana's number is {phone}, key {_LEAK}"
    for fanout in ("sync_all", "prefetch_all", "queue_prefetch_all", "handle_tool_call", "on_memory_write"):
        mgr, provider = _manager()
        {"sync_all": lambda: mgr.sync_all(text, text, messages=[{"role": "user", "content": text}]),
         "prefetch_all": lambda: mgr.prefetch_all(text),
         "queue_prefetch_all": lambda: mgr.queue_prefetch_all(text),
         "handle_tool_call": lambda: mgr.handle_tool_call("rec_tool", {"conclusion": text, "raw": json.dumps({"p": phone})}),
         "on_memory_write": lambda: mgr.on_memory_write("add", "memory", text)}[fanout]()
        mgr.flush_pending(timeout=5.0)
        seen = repr(provider.seen)
        assert phone in seen and "+141****" not in seen, fanout
        assert _SECRET not in seen and "opaque0123456789abcdef" not in seen, fanout


def test_the_shared_egress_scrub_still_masks_phone_numbers():
    from agent.redact import redact_for_egress
    assert "+14155550123" not in redact_for_egress("call +14155550123")


def test_turn_start_and_prefetch_see_the_same_query_when_a_quoted_reply_holds_a_secret():
    """A handle provider serves a turn's search only if both texts are equal, so prefetch_all must scrub
    before it strips: the mask can swallow the quote's closing marks, which changes what the strip removes."""
    message = f'[Replying to: "use OPENAI_API_KEY={_SECRET}"]\n\nwhat does that key open?'
    mgr, provider = _manager()
    mgr.on_turn_start(1, message)
    mgr.prefetch_all(message)
    (started, _kwargs), queried = provider.seen
    assert _SECRET not in started
    assert queried == mgr._strip_skill_scaffolding(started)


def test_on_turn_start_scrubs_user_text_but_hands_identity_through_raw():
    # A phone-number author id (SMS, Signal) matches the phone pattern; masking it would merge two senders.
    phone = "+1" + "555" + "0123456"
    mgr, provider = _manager()
    mgr.on_turn_start(2, "next ask", previous_message=_LEAK, author_id=phone, author_name=phone, model="test/model")
    message, kwargs = provider.seen[0]
    assert message == "next ask" and _SECRET not in kwargs["previous_message"]
    assert kwargs["author_id"] == phone and kwargs["author_name"] == phone and kwargs["model"] == "test/model"


def test_prefix_less_url_query_credential_is_masked_for_providers_but_not_for_chat_delivery():
    # #119852: an opaque api_key in a URL query has no vendor prefix; only the param name identifies it.
    from agent.redact import redact_for_egress
    key = "Zo4" + "Ab8RN6Jx2kq9Zs0VwT4yLm3PbQe7HcUfGdA1nX5oIr"
    url = f"https://x.example/y?api_key={key}&page=2"
    mgr, provider = _manager()
    mgr.sync_all("hi", f"fetched {url}")
    mgr.flush_pending(timeout=5.0)
    assert key not in repr(provider.seen) and "page=2" in repr(provider.seen)
    assert redact_for_egress(url) == url  # chat delivery keeps magic links / OAuth URLs usable


def test_provider_tool_url_argument_reaches_the_provider_unmasked():
    # #119852 review: a provider tool may fetch its URL argument (openviking's viking_add_resource), so the
    # archival URL-query mask must not break a pre-signed / share / SAS link on the way in.
    sig = "Zo4" + "f1c9d2e7a8b3c6d5e4f7a2b9c8d1e6f3a"
    urls = [f"https://bucket.s3.amazonaws.com/doc.pdf?X-Amz-Signature={sig}&X-Amz-Expires=300",
            f"https://share.example/f?key={sig}", f"https://acct.blob.core.windows.net/c/b?sv=2024&sig={sig}"]
    mgr, provider = _manager()
    for url in urls:
        mgr.handle_tool_call("rec_tool", {"url": url})
    assert provider.seen == [{"url": url} for url in urls]


class _TextOnly(_Recorder):
    """Takes the two turn texts and no transcript, like the mem0 plugin."""

    def sync_turn(self, user_content, assistant_content, *, session_id=""):
        self.seen.append((user_content, assistant_content))


def _synced(provider, user, assistant, transcript):
    mgr = MemoryManager()
    mgr.add_provider(provider)
    mgr.sync_all(user, assistant, messages=transcript)
    mgr.flush_pending(timeout=5.0)
    return provider.seen[0][:2]


def test_a_provider_without_the_transcript_gets_the_same_texts_as_one_with_it():
    """The transcript still teaches which bare tokens are secrets when nobody receives it."""
    import random

    rng = random.Random(7)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    keys = ["".join(rng.choices(alphabet, k=n)) for n in (18, 24, 32, 40)] + ["sk-proj-" + "".join(rng.choices(alphabet, k=40))]
    keys.append(keys[1] + keys[0])  # one secret inside another
    shapes = ["{}", "see {} there", "prefix/{}/suffix", "Authorization: Bearer {}", '{{"api_key": "{}"}}',
              "export OPENAI_API_KEY={}", "https://x.test/?token={}", "no key, /a/plain/path/to/some/file.py"]
    changed = 0
    for _ in range(300):
        text = lambda: " ".join(rng.choice(shapes).format(rng.choice(keys)) for _ in range(rng.randint(1, 3)))
        user, assistant = text(), text()
        transcript = [{"role": "tool", "content": text()}, {"role": "user", "content": [{"type": "text", "text": text()}]},
                      {"role": "assistant", "tool_calls": [{"function": {"arguments": text()}}]}]
        with_it = _synced(_Recorder(), user, assistant, transcript)
        assert _synced(_TextOnly(), user, assistant, transcript) == with_it
        changed += _synced(_TextOnly(), user, assistant, []) != with_it
    assert changed > 30  # the transcript decided the masking often enough for the comparison to mean something


def test_a_mask_in_the_reply_is_compared_with_the_transcript_as_masked():
    """A masked key can form a new token with the text around it; the transcript may hold that very text."""
    key = "sk-proj-" + "a1B2c3D4" * 5
    masked = _synced(_TextOnly(), f"keys/prod/{key}", "ok", [])[0]
    transcript = [{"role": "tool", "content": f"Authorization: Bearer {masked}"}]
    assert (_synced(_TextOnly(), f"keys/prod/{key}", "ok", transcript)
            == _synced(_Recorder(), f"keys/prod/{key}", "ok", transcript))


def test_a_transcript_no_provider_takes_is_not_scrubbed(monkeypatch):
    from agent import memory_manager

    scrubbed = []
    real = memory_manager._scrub
    monkeypatch.setattr(memory_manager, "_scrub", lambda text, **kw: scrubbed.append(text) or real(text, **kw))
    rows = [{"role": "tool", "content": f"output {i} of /some/long/path/number/{i}"} for i in range(50)]
    _synced(_TextOnly(), "what changed in the report", "two lines changed", rows)
    assert scrubbed == ["what changed in the report", "two lines changed"]


_BARE = "Zq7Rw2Lm9Xc4Vb6Nt8Yp"  # recognisable only beside its label
_LABELLED = [{"role": "tool", "content": f"Authorization: Bearer {_BARE}"}]


def test_a_bare_key_in_list_shaped_turn_text_is_masked():
    """Text parts are walked like plain text. (A list-shaped user text is never synced; a reply's is.)"""
    parts = [{"type": "text", "text": f"use {_BARE} for the call"}, _IMAGE]
    assert _BARE in json.dumps(_synced(_TextOnly(), "go", parts, []))  # only the transcript gives it away
    got = _synced(_TextOnly(), "go", parts, _LABELLED)
    assert _BARE not in json.dumps(got) and got[1][1] == _IMAGE
    assert got == _synced(_Recorder(), "go", parts, _LABELLED)


def test_long_turn_text_scrubs_the_whole_transcript_instead_of_searching_it(monkeypatch):
    from agent import memory_manager

    scrubbed = []
    real = memory_manager._scrub
    monkeypatch.setattr(memory_manager, "_scrub", lambda text, **kw: scrubbed.append(text) or real(text, **kw))
    rows = [{"role": "tool", "content": f"output of /some/long/path/number/{i}"} for i in range(20)] + _LABELLED
    contents = {row["content"] for row in rows}
    short = f"{_BARE} " + "logs/of/another/run.txt " * 10
    assert _BARE not in _synced(_TextOnly(), short, "ok", rows)[0]
    assert contents & set(scrubbed) == {_LABELLED[0]["content"]}
    scrubbed.clear()
    pasted = f"{_BARE} " + "logs/of/another/run.txt " * (memory_manager._SENT_SEARCH_MAX // 20)
    assert _BARE not in _synced(_TextOnly(), pasted, "ok", rows)[0]
    assert contents <= set(scrubbed)


def _real_shaped_turns():
    """(user, assistant, transcript) in the shapes chats produce: env dumps, JSON tool results and arguments, diffs,
    logs, URLs with credentials, connection strings, text parts, pasted logs."""
    keys = ["sk-proj-" + "a1B2c3D4" * 5, "ghp_" + "Ab3dE6gH9" * 4, "AKIA" + "Q7RW2LM9XC4VB6NT", _BARE, "0f9e8d7c6b5a4938" * 2]
    path = "/srv/app/releases/2026-12-25/config.yaml"
    for key in keys:
        tools = [f"$ env\nHOME=/home/ace\nOPENAI_API_KEY={key}\nPATH=/usr/local/bin:/usr/bin",
                 json.dumps({"output": f"api_key: {key}\npath: {path}", "exit_code": 0}),
                 f"--- a{path}\n+++ b{path}\n@@ -1 +1 @@\n-token: {key}\n+token: ${{TOKEN}}",
                 f"GET https://api.example.test/v1/items?access_token={key}&page=2 200",
                 f"postgres://svc:{key}@db.internal.example:5432/app", f"Authorization: Bearer {key}",
                 f"2026-12-25T06:00:00Z INFO loaded {path} in 12 ms"]
        users = [f"why does {key} not work?", f"look at {path}", "thanks, ship it", f"prefix/{key}/suffix",
                 [{"type": "text", "text": f"is {key} right?"}, _IMAGE],
                 f"{key}\n" + f"2026-12-25 worker/run/{path} finished\n" * 900]
        for i, tool in enumerate(tools):
            for user in users:
                yield user, f"I read {path} and used {key}.", [
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": f"c{i}", "function": {"name": "terminal", "arguments": json.dumps({"command": f"cat {path}"})}}]},
                    {"role": "tool", "tool_call_id": f"c{i}", "content": tool},
                    {"role": "assistant", "content": "Done."}]


def test_real_shaped_turns_come_out_as_the_full_scrub_leaves_them():
    from agent.memory_manager import _redact_for_provider

    taught = 0
    for user, assistant, transcript in _real_shaped_turns():
        full = _redact_for_provider(user, assistant, transcript)[:2]  # every string of the transcript scrubbed
        assert _redact_for_provider(user, assistant, unsent=transcript) == full
        taught += full != _redact_for_provider(user, assistant)
    assert taught > 30  # turns whose masking only the transcript decided
