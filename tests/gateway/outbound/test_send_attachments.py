"""Which ``MEDIA:`` tags of a ``hermes send`` message name an attachment, and what happens to one that cannot go."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import Platform
from gateway.outbound.attachments import bind_relative_media_tags, unsent_media_tags
from gateway.outbound.send import send_message_tool


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEDIA_DELIVERY_STRICT", "0")
    for name in ("chart.png", "my notes.pdf", "Makefile"):
        (tmp_path / name).write_bytes(b"x")
    return tmp_path


@pytest.mark.parametrize("text", [
    "NAS /mnt/MEDIA:92% full", "MEDIA:92% full", "MEDIA: /mnt/media 92% full", "check MEDIA:OK", "MEDIA: the new chart is up",
    "Social Media: see https://example.com/a.png", "use MEDIA:<path> to attach", "no tag, ./chart.png",
    "write `MEDIA:./nope.png` in the text", "write `MEDIA:./chart.png` in the text", "```\nMEDIA:chart.png\n```",
    'MEDIA: "Dune" is playing', "MEDIA: https://example.com is down", "check MEDIA:OK; see `report.pdf`", "> MEDIA:./chart.png", '{"out": "MEDIA:./chart.png"}',
])
def test_text_that_names_no_attachment_is_left_alone(folder, text):
    assert bind_relative_media_tags(text, str(folder)) == text
    assert unsent_media_tags(text) == []


@pytest.mark.parametrize("tag, name", [
    ("MEDIA:./chart.png", "chart.png"), ("MEDIA:chart.png", "chart.png"), ("MEDIA: chart.png", "chart.png"),
    ("MEDIA:./my notes.pdf", "my notes.pdf"), ("MEDIA:my notes.pdf", "my notes.pdf"),
    ('MEDIA:"my notes.pdf"', "my notes.pdf"), ("MEDIA:Makefile", "Makefile"), ("MEDIA:`./chart.png`", "chart.png"),
    ('MEDIA: "my notes.pdf"', "my notes.pdf"), ("MEDIA: my notes.pdf", "my notes.pdf"), ('MEDIA: "Makefile"', "Makefile"),
])
def test_a_relative_tag_becomes_a_deliverable_absolute_one(folder, tag, name):
    from gateway.platforms.base import BasePlatformAdapter
    media, cleaned = BasePlatformAdapter.extract_media(bind_relative_media_tags(f"see {tag} please", str(folder)))
    kept = BasePlatformAdapter.filter_media_delivery_paths(media)
    assert [path for path, _ in kept] == [str((folder / name).resolve())]
    assert "MEDIA" not in cleaned


@pytest.mark.parametrize("tag", ["MEDIA:https://example.com/a.png", "MEDIA:/nowhere/run.log", "MEDIA:gone.pdf",
                                 "MEDIA:my gone file.pdf", 'MEDIA: "my gone file.pdf"',
                                 "MEDIA: https://example.com/download", 'MEDIA: "https://example.com/download"'])
def test_a_tag_left_in_the_text_is_reported(tag):
    assert len(unsent_media_tags(f"see {tag}")) == 1


@pytest.mark.parametrize("files, tag, caption", [
    (["build output.log"], "MEDIA: build output.log", ""),
    (["build output.log"], "MEDIA:build output.log", ""),
    (["build output.log"], "MEDIA: build output.log for details", "for details"),
    (["build output.log"], "MEDIA: build output.log for comparison with report.pdf", "for comparison with report.pdf"),
    (["build output nightly.log", "build output"], "MEDIA: build output nightly.log", ""),
    (["my draft.pdf final.pdf", "my draft.pdf"], "MEDIA: my draft.pdf final.pdf", ""),
    (['the "new" plan.log'], 'MEDIA: the "new" plan.log', ""),
    (["build output.log"], "MEDIA: build output.log（详见 report.pdf）", "（详见 report.pdf）"),
    (['the plan Bob\'s "new".log', "the plan"], 'MEDIA: the plan Bob\'s "new".log', ""),
])
def test_an_unquoted_spaced_name_attaches_exactly_the_longest_existing_file(folder, files, tag, caption):
    from gateway.platforms.base import BasePlatformAdapter
    for name in files:
        (folder / name).write_bytes(b"x")
    media, cleaned = BasePlatformAdapter.extract_media(bind_relative_media_tags(f"see {tag}", str(folder)))
    assert [path for path, _ in BasePlatformAdapter.filter_media_delivery_paths(media)] == [str((folder / files[0]).resolve())]
    assert cleaned.split() == ["see", *caption.split()]


@pytest.mark.parametrize("namesake", [[], ["Build checklist [final"]])
@pytest.mark.parametrize("end", ["", "."])
def test_a_file_whose_name_ends_in_a_bracket_is_attached(folder, namesake, end):
    for name in ["Build checklist [final]", *namesake]:
        (folder / name).write_bytes(b"x")
    message = bind_relative_media_tags(f"Ready MEDIA: Build checklist [final]{end}", str(folder))
    result, send = _tool_send("telegram:123", message, require_media=True)
    assert result["success"] is True
    assert [path for path, _ in send.await_args.kwargs["media_files"]] == [str((folder / "Build checklist [final]").resolve())]


def _tool_send(target, message, *, send_result=None, **args):
    platform = Platform(target.split(":", 1)[0])
    pconfig = SimpleNamespace(enabled=True, token="tok", extra={})
    config = SimpleNamespace(platforms={platform: pconfig}, get_home_channel=lambda _p: None)
    send = AsyncMock(return_value=send_result or {"success": True})
    with patch("gateway.config.load_gateway_config", return_value=config), \
         patch("gateway.outbound.send.run_async", side_effect=asyncio.run), \
         patch("gateway.outbound.send._send_to_platform", new=send), \
         patch("gateway.mirror.mirror_to_session", return_value=True):
        return json.loads(send_message_tool({"target": target, "message": message, **args})), send


@pytest.mark.parametrize("target", ["sms:+15550000001", "email:a@example.com"])
def test_a_text_only_platform_refuses_before_sending(folder, target):
    result, send = _tool_send(target, f"report MEDIA:{folder / 'chart.png'}", require_media=True)
    assert "chart.png" in result["error"]
    send.assert_not_awaited()


@pytest.mark.parametrize("warning, delivered", [
    ("Failed to send media /x.pdf: Request Entity Too Large", False),
    ("Failed to send media /do not resend.pdf: Request Entity Too Large", False),
    ("MEDIA attachments were omitted for teams; ...", False),
    ("Failed to send media /x.pdf: Timed out (Telegram may still deliver it; do not resend)", True),
    ("Telegram never confirmed a photo album; it may already be in the chat, so it was not resent", True),
])
def test_success_follows_what_the_sender_says_about_the_attachment(folder, warning, delivered):
    result, _ = _tool_send("telegram:123", f"report MEDIA:{folder / 'chart.png'}",
                           send_result={"success": True, "warnings": [warning]})
    assert result["success"] is delivered
    assert ("error" in result) is not delivered
