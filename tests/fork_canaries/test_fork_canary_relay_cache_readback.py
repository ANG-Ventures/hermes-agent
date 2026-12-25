"""Fork canary: on a Claude relay lane each request reads the previous prompt back from the provider's cache.

2026-12-23, parity merge #1312: the system prompt went from two parts to three and the middle one (skills index,
~43k tokens) lost its cache marker from the second message on. The relay reads an unmarked system part as volatile
and moves it into the LATEST user message, so every call re-sent it uncached. Every unit test stayed green: each side
was right alone. This file joins the three sides: a real ``AIAgent`` sends a growing session over HTTP, ``relocate``
does what the relay does to the system parts, and ``read_back`` applies the provider's cache rule to the result.

``relocate`` is a model of the relay, not its code. Card t_c3902c1d checked it block for block against the relay's
own function; if the relay changes where it puts a system part, change it here too.
"""

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.fakes.providers.anthropic_messages import AnthropicMessagesServer, Reply, Text, Thinking, ToolUse

FILLER = "lorem ipsum dolor sit amet "
FLOOR = 0.98  # measured: 100% on every shape before the merge, 72-78% after it
LOOKBACK = 20  # positions the provider searches back from a breakpoint


def _reminder(texts):
    return "\n\n".join(f"<system-reminder>\n{t}\n</system-reminder>" for t in texts)


def _blocks(content):
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def _prepend(content, text):
    blocks = _blocks(content)
    for i, block in enumerate(blocks):
        if block["type"] == "text":
            blocks[i] = {**block, "text": f"{text}\n\n{block['text']}" if block["text"] else text}
            return blocks
    return [{"type": "text", "text": text}, *blocks]


def _place_latest(content, text):
    blocks = _blocks(content)
    if blocks and (blocks[0]["type"] == "tool_result" or any(b.get("cache_control") for b in blocks)):
        return [*blocks, {"type": "text", "text": text}]
    return _prepend(content, text)


def relocate(body):
    """The first system part stays; a marked later part moves to the first user message, an unmarked one to the last."""
    system, messages = _blocks(body["system"]), [dict(m) for m in body["messages"]]
    stable = [b["text"] for b in system[1:] if b.get("cache_control")]
    volatile = [b["text"] for b in system[1:] if not b.get("cache_control")]
    users = [i for i, m in enumerate(messages) if m["role"] == "user"]
    first, last = messages[users[0]], messages[users[-1]]
    if first is last and not any(b.get("cache_control") for b in _blocks(first["content"])):
        stable, volatile = stable + volatile, []
    if stable:
        first["content"] = _prepend(first["content"], _reminder(stable))
    if volatile:
        last["content"] = _place_latest(last["content"], _reminder(volatile))
    return {**body, "system": system[:1], "messages": messages}


def _prefix(body):
    """(prefix hash, prefix size, lookback position, marked) after each block, in cache order."""
    parts = [("tools", t) for t in body.get("tools") or []] + [("system", b) for b in body["system"]]
    parts += [(f"{i}:{m['role']}", b) for i, m in enumerate(body["messages"]) for b in _blocks(m["content"])]
    out, digest, size, position, previous = [], "", 0, 0, None
    for where, block in parts:
        text = where + json.dumps({k: v for k, v in block.items() if k != "cache_control"}, sort_keys=True)
        digest, size = hashlib.sha256((digest + text).encode()).hexdigest(), size + len(text)
        kind = block.get("type")
        # A run of parallel tool calls, or of their results, is one position.
        position += not (kind == previous and kind in ("tool_use", "tool_result"))
        previous = kind
        out.append((digest, size, position, bool(block.get("cache_control"))))
    return out


def read_back(bodies):
    """Share of every previous prompt that the next request reads from cache: each breakpoint stores the prefix up to
    it, and a request reads the longest stored prefix within LOOKBACK positions of one of its own breakpoints."""
    stored, previous, wanted, read = set(), 0, 0, 0
    for body in bodies:
        prefix = _prefix(body)
        marks = [p for p in prefix if p[3]]
        assert len(marks) <= 4, "the provider refuses more than 4 breakpoints"
        hit = max((size for digest, size, position, _ in prefix if digest in stored
                   and any(0 <= m[2] - position <= LOOKBACK for m in marks)), default=0)
        stored |= {m[0] for m in marks}
        wanted, read = wanted + previous, read + min(hit, previous)
        previous = prefix[-1][1]
    return read / wanted


def _step(n, parallel=1, think=False):
    calls = [ToolUse("terminal", {"command": f"echo {n}-{p} {FILLER * 5}"}) for p in range(parallel)]
    return Reply(([Thinking(f"step {n} {FILLER * 10}", f"sig{n}==")] if think else []) + [Text(f"step {n}"), *calls])


# One list of model replies per user turn.
SHAPES = {
    "chat": [[Reply([Text(f"answer {t} " + FILLER * 20)])] for t in range(6)],
    "tool loop": [[*(_step(n) for n in range(8)), Reply([Text("done")])]],
    "parallel tools": [[*(_step(n, parallel=8) for n in range(5)), Reply([Text("done")])]],
    "thinking on alternate steps": [[*(_step(n, think=n % 2 == 0) for n in range(8)), Reply([Text("done")])]],
    "loops and user turns": [[*(_step(10 * t + n, 2, n == 0) for n in range(3)), Reply([Text(f"done {t}")])]
                             for t in range(3)],
}


def _send_session(turns):
    """Request bodies of one gateway-style session (its turn context is an API-time tail) on a relay lane."""
    from run_agent import AIAgent

    home = Path(os.environ["HERMES_HOME"])
    for n in range(60):  # the skills index is the part the 2026-12-23 merge stopped caching
        skill = home / "skills" / f"canary-{n}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: canary-{n}\ndescription: {FILLER * 4}\n---\n\nbody\n", encoding="utf-8")
    with AnthropicMessagesServer([reply for turn in turns for reply in turn]) as relay:
        (home / "config.yaml").write_text(
            f"model:\n  provider: claude-alr\n  default: claude-opus-5-5\n  base_url: {relay.base_url}\n"
            "updates:\n  check: false\nmodels_dev:\n  url: http://127.0.0.1:9/api.json\n"
            "skills:\n  creation_nudge_interval: 0\nmemory:\n  nudge_interval: 0\n", encoding="utf-8")
        agent = AIAgent(provider="claude-alr", base_url=relay.base_url, api_key="test-key",
                        api_mode="anthropic_messages", model="claude-opus-5-5", quiet_mode=True, platform="discord",
                        enabled_toolsets=["terminal", "skills"], skip_memory=True,
                        ephemeral_system_prompt="Turn context: a chat thread. " + FILLER * 20)
        history = []
        for n, _turn in enumerate(turns):
            history = agent.run_conversation(f"turn {n} " + FILLER * 10, conversation_history=history)["messages"]
        agent.close()
        return [r["body"] for r in relay.main_requests()]


@pytest.mark.parametrize("shape", SHAPES)
def test_each_request_reads_the_previous_prompt_back(shape):
    bodies = _send_session(SHAPES[shape])
    assert len(bodies) == sum(len(turn) for turn in SHAPES[shape])
    share = read_back([relocate(b) for b in bodies])
    system = [(len(b["text"]), "marked" if b.get("cache_control") else "UNMARKED") for b in bodies[-1]["system"]]
    assert share >= FLOOR, f"{shape}: only {share:.1%} of the previous prompt is read back; system parts sent: {system}"
