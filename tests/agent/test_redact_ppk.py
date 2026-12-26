"""PuTTY private keys in finished text: escaped line breaks and a short last body line (t_2f41f991).

Keys are random per run and their header names are joined at run time, so no key literal sits in this file.
"""

import asyncio
import base64
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.redact import redact_for_egress, redact_sensitive_text
from gateway.platforms.base import BasePlatformAdapter
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

_LINES = "Private-" + "Lines: "
_MAC = "Private-" + "MAC: "
_MARK = "[REDACTED PRIVATE KEY]"
_BREAKS = {"lf": "\n", "crlf": "\r\n", "escaped-lf": "\\n", "escaped-crlf": "\\r\\n", "twice-escaped-lf": "\\\\n"}


def _b64_line(length: int = 64) -> str:
    return base64.b64encode(os.urandom(48)).decode()[:length]


def _ppk(version: int, eol: str, last: int, full_lines: int = 2) -> tuple[str, list[str]]:
    body = [_b64_line() for _ in range(full_lines)] + [_b64_line(last)]
    head = [f"PuTTY-User-Key-File-{version}: ssh-rsa", "Encryption: none", "Comment: laptop",
            "Public-Lines: 1", _b64_line(), f"{_LINES}{len(body)}"]
    return eol.join([*head, *body, _MAC + os.urandom(20).hex(), "after"]), body


def _shown_body(out: str, eol: str) -> str:
    """What stands between the ``Private-Lines`` header line and the MAC line."""
    return out.split(_LINES, 1)[1].split(eol, 1)[1].split(_MAC, 1)[0]


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
def test_a_whole_ppk_shows_no_body_line_at_any_last_line_length(version, eol):
    for last in range(1, 65):
        for full_lines in (0, 1, 2):
            text, _ = _ppk(version, eol, last, full_lines)
            for out in (redact_for_egress(text), redact_sensitive_text(text, force=True, file_read=True)):
                assert _shown_body(out, eol) == _MARK + eol, (last, full_lines)
                assert out.endswith(eol + "after")


@pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
@pytest.mark.parametrize("footer", ["", "{eol}", "{eol}Priv", "{eol}Private-", '"}}', '\\"}}', '\\\\\\"}}', "{eol}```"])
def test_the_counted_last_line_is_masked_when_the_footer_is_cut(eol, footer):
    text, body = _ppk(3, eol, 6)
    out = redact_for_egress(text.split(eol + _MAC)[0] + footer.format(eol=eol))
    assert not [line for line in body if line in out]


@pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
def test_a_word_after_the_counted_lines_and_header_prose_stay(eol):
    text, _ = _ppk(3, eol, 64)
    out = redact_for_egress(text.split(_MAC)[0] + "done" + eol)
    assert out.endswith(_MARK + eol + "done" + eol)
    for label in ("Notes: checked", "Address: home", "MACs: two", ""):
        tail = f"done{eol}Private-{label}{eol}"
        assert redact_for_egress(text.split(_MAC)[0] + tail).endswith(_MARK + eol + tail)
    for prose in (f"{_LINES}2{eol}done{eol}Private-Notes: x", f"{_LINES}3{eol}means three lines", f"{_LINES}1{eol}done{eol}", f"My-{_LINES}1{eol}{_b64_line()}"):
        assert redact_for_egress(prose) == prose


@pytest.mark.parametrize("dumps", [0, 1, 2, 3])
@pytest.mark.parametrize("gutter", ["{n:6d}\t", "{n:6d}|", "\t", "\t{n}:\t"])
@pytest.mark.parametrize("footer", [True, False])
def test_a_numbered_or_indented_ppk_in_nested_json_shows_no_body_line(dumps, gutter, footer):
    for last in (1, 6, 15, 16, 64):
        text, body = _ppk(3, "\n", last)
        while body[-1] in tuple("nrt0123456789"):  # reads the same as an escape or a line number
            text, body = _ppk(3, "\n", last)
        lines = text.split("\n") if footer else text.split("\n" + _MAC)[0].split("\n")
        out = "\n".join(gutter.format(n=n) + line for n, line in enumerate(lines, 1))
        for _ in range(dumps):
            out = json.dumps({"stdout": out})
        shown = redact_for_egress(out)
        assert _MARK in shown
        # A one-character line is too short to search for: look only at what follows the header.
        after = shown.split(_LINES, 1)[1].split(_MARK, 1)[1].split("Private-", 1)[0]
        assert not [line for line in body if line in (shown if len(line) > 5 else after)], last
        while dumps and isinstance(shown, str) and shown.startswith("{"):
            shown = json.loads(shown)["stdout"]  # the closing quotes survive


@pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
@pytest.mark.parametrize("gutter", ["", "{n:6d}|", "{n:6d}\t"])
def test_a_block_half_masked_by_an_earlier_pass_is_finished(eol, gutter):
    """A stream tick can mask the lines it has; the rest of the key arrives after the marker."""
    text, body = _ppk(3, eol, 8)
    lines = [gutter.format(n=n) + line for n, line in enumerate(text.split(eol), 1)]
    for arrived in (7, 8):  # one or both full lines
        out = redact_for_egress(redact_for_egress(eol.join(lines[:arrived]) + eol) + eol.join(lines[arrived:]))
        assert not [line for line in body if line in out], arrived
        assert out.count(_MARK) == 1 and out.endswith("after")
    masked = f"{_LINES}3{eol}{_MARK}"
    for tail in ("", eol, f"{eol}done{eol}", f"{eol}done{eol}Private-Notes: x"):
        assert redact_for_egress(masked + tail) == masked + tail
    # The marker stands for an unknown number of lines, so the count says nothing about the next word.
    assert redact_for_egress(f"{masked}{eol}{body[0]}{eol}{body[1]}{eol}done{eol}") == f"{masked}{eol}done{eol}"


@pytest.mark.parametrize("blank", ["\n    ", "\r\n\t", "\\n    ", "\\\\n", "\\", "\n12|", "\n1", " ", "\\t", "\\\\t",
                                   "\n\\t", "\\n12\\t", '\\"', "\n[REDACTED PRIVATE KEY]"])
@pytest.mark.parametrize("repeat", [30, 40_000])
def test_blank_lines_after_the_block_scan_in_linear_time(blank, repeat):
    text, _ = _ppk(3, "\n", 6)
    text = text.split(_MAC)[0].rstrip("\n") + blank * repeat + "\n```"
    from agent.redact import _redact_private_key_blocks

    started = time.process_time()
    out = _redact_private_key_blocks(text)
    assert time.process_time() - started < 0.1
    assert _MARK in out


def _adapter():
    cls = type("ChatAdapter", (BasePlatformAdapter,), {"MAX_MESSAGE_LENGTH": 4000})
    cls.__abstractmethods__ = frozenset()
    adapter = cls.__new__(cls)
    adapter._typing_paused = set()
    adapter._fatal_error_message = None
    adapter.send = AsyncMock(side_effect=lambda **kw: SimpleNamespace(success=True, message_id="m1"))
    adapter.edit_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(success=True, message_id=kw["message_id"]))
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("eol", _BREAKS.values(), ids=_BREAKS)
@pytest.mark.parametrize("step", [7, 5000])
async def test_a_finished_streamed_reply_shows_no_ppk_body_line(eol, step):
    key, body = _ppk(3, eol, 6)
    reply = f"Here is the tool result:\n```\n{key}\n```\nDone."
    adapter = _adapter()
    consumer = GatewayStreamConsumer(adapter, "chat", StreamConsumerConfig(
        edit_interval=0.0, buffer_threshold=1, cursor=""))
    task = asyncio.create_task(consumer.run())
    for i in range(0, len(reply), step):
        consumer.on_delta(reply[i:i + step])
        await asyncio.sleep(0)
    consumer.finish()
    await task
    shown = [c.kwargs["content"] for c in adapter.send.call_args_list + adapter.edit_message.call_args_list]
    assert shown and shown[-1].endswith("Done.") and _MARK in shown[-1]
    assert not [line for line in body for text in shown if line in text]
