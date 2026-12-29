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
    "NAS /mnt/MEDIA:92% full", "disk MEDIA:92% full", "check MEDIA:OK", "the MEDIA: tag is documented",
    "[[note]] MEDIA: tag is documented",
    "Social Media: see https://example.com/a.png", "use MEDIA:<path> to attach", "no tag, ./chart.png",
    "write `MEDIA:./nope.png` in the text", "write `MEDIA:./chart.png` in the text", "```\nMEDIA:chart.png\n```",
    'now on MEDIA: "Dune" is playing', "check MEDIA:OK; see `report.pdf`", "> MEDIA:./chart.png", '{"out": "MEDIA:./chart.png"}',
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
                                 "MEDIA: https://example.com is down", "MEDIA: my gone file.pdf", "MEDIA: gone.pdf for details",
                                 "MEDIA: my folder/gone file", r"MEDIA:.\gone file", r"MEDIA: ..\out\gone.log", "MEDIA: /mnt/media 92% full", "MEDIA: https://example.com/download", 'MEDIA: "https://example.com/download"'])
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


@pytest.mark.parametrize("message, looked_for", [
    ("MEDIA: my gone file.pdf", "my gone file.pdf"), ("Your report\n  MEDIA: my gone file.pdf\nBye", "my gone file.pdf"),
    ("MEDIA: my gone file", "my gone file"), ("MEDIA:'my gone file'", "my gone file"), ("MEDIA:<path>", "<path>"),
    ("[[as_document]] MEDIA: my gone file", "my gone file"), ("MEDIA:", ""), ("MEDIA: chart", "chart"),
    ("Your report MEDIA: my gone file.pdf", "my gone file.pdf"), ("MEDIA:./chart.png MEDIA: my gone file.pdf", "my gone file.pdf"),
    ("Your report MEDIA: my folder/gone file", "my folder/gone file"),
    ("MEDIA: gone \"new\" plan", "gone \"new\" plan"), ("MEDIA: chart.png.sig", "chart.png.sig"),
])
def test_a_missing_file_is_refused_with_the_quoted_form(folder, monkeypatch, message, looked_for):
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", message, require_media=True)
    send.assert_not_awaited()
    path = f"{folder}/{looked_for}"
    assert f"cannot attach {path} (" in result["error"]
    assert f"MEDIA:{chr(39) + path + chr(39) if chr(34) in path else chr(34) + path + chr(34)}" in result["error"]


@pytest.mark.parametrize("path", ["my notes.pdf", "'my notes.pdf'", "{folder}/build output.log", "~/build output.log"])
def test_a_line_that_begins_with_the_tag_attaches_the_exact_file_and_keeps_the_other_lines(folder, monkeypatch, path):
    for name in ("build", "build output.log"):
        (folder / name).write_bytes(b"x")
    monkeypatch.chdir(folder)
    monkeypatch.setenv("HOME", str(folder))
    path = path.format(folder=folder)
    result, send = _tool_send("telegram:123", f"Your report\nMEDIA: {path}\nBye", require_media=True)
    assert result["success"] is True
    assert [sent for sent, _ in send.await_args.kwargs["media_files"]] == [str((folder / path.strip("'").rsplit("/")[-1]).resolve())]
    assert send.await_args.args[3].split() == ["Your", "report", "Bye"]


@pytest.mark.parametrize("files", [
    ["team's notes", "team"], ["report.pdf draft"], ["report.pdf draft", "report.pdf"]])
@pytest.mark.parametrize("tag", ["MEDIA:", "MEDIA: ", "MEDIA:{folder}/", "MEDIA: {folder}/"])
@pytest.mark.parametrize("caption", ["", "\nfor you", " [[as_document]]"])
def test_a_line_tag_attaches_the_exact_name_not_a_shorter_namesake(folder, monkeypatch, files, tag, caption):
    for name in files:
        (folder / name).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", tag.format(folder=folder) + files[0] + caption, require_media=True)
    assert result["success"] is True
    assert [sent for sent, _ in send.await_args.kwargs["media_files"]] == [str((folder / files[0]).resolve())]
    assert send.await_args.args[3].strip() == caption.replace("[[as_document]]", "").strip()


@pytest.mark.parametrize("files, name", [
    (["quarterly"], "quarterly report.pdf"), (["report.pdf"], "report.pdf draft"), (["report.pdf"], "report.pdf（draft）"),
    (["quarterly", "report.pdf"], "quarterly report.pdf"), (["team"], "team's notes")])
@pytest.mark.parametrize("tag", ["MEDIA: ", "Your report\n  [[as_document]] MEDIA:{folder}/"])
def test_a_line_tag_never_sends_a_shorter_file_for_a_missing_name(folder, monkeypatch, files, name, tag):
    for file in files:
        (folder / file).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", tag.format(folder=folder) + name, require_media=True)
    send.assert_not_awaited()
    assert "Nothing was sent" in result["error"] and "not found" in result["error"]


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("tag", ["MEDIA: ", "Your report\n  MEDIA:{folder}/"])
def test_a_line_tag_no_quote_can_go_around_is_refused(folder, monkeypatch, exists, tag):
    name = "report.pdf \"Bob's draft\" `v2`"
    for file in ("report.pdf", *([name] if exists else [])):
        (folder / file).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", tag.format(folder=folder) + name, require_media=True)
    send.assert_not_awaited()
    assert f"Nothing was sent: cannot attach {folder}/{name} (" in result["error"]


@pytest.mark.parametrize("message, path", [
    ("MEDIA: report.pdf `draft`", "report.pdf `draft`"), ('MEDIA: "report.pdf `draft`" for you', "report.pdf `draft`"),
    ("MEDIA: report.pdf ```\nsome code\n```", "report.pdf ```"), ("MEDIA: report.pdf `a MEDIA: chart.png b`", "report.pdf `a")])
def test_a_line_tag_the_extractor_reads_as_another_file_is_refused(folder, monkeypatch, message, path):
    (folder / "report.pdf").write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", message, require_media=True)
    send.assert_not_awaited()
    assert f"Nothing was sent: cannot attach {folder}/{path}" in result["error"]


@pytest.mark.parametrize("name, written", [
    ("it`s.pdf", "it`s.pdf"), ("a\"b'c`d.pdf", "a\"b'c`d.pdf"), ("report.pdf。", "report.pdf。。")])
def test_a_line_tag_sends_the_odd_name_that_exists_not_its_neighbour(folder, monkeypatch, name, written):
    for file in ("report.pdf", name):
        (folder / file).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", "MEDIA: " + written, require_media=True)
    assert result["success"] is True
    assert [sent for sent, _ in send.await_args.kwargs["media_files"]] == [str((folder / name).resolve())]


@pytest.mark.parametrize("mark", ['"', "'", "`"])
def test_a_line_tag_never_sends_the_neighbour_of_a_name_with_every_quote(folder, monkeypatch, mark):
    name = "a\"b'c`d.pdf"
    for file in (name + mark, name):
        (folder / file).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", f"MEDIA: {name}{mark}", require_media=True)
    send.assert_not_awaited()
    assert f"Nothing was sent: cannot attach {folder}/{name}{mark} (the quotes" in result["error"]


@pytest.mark.parametrize("other_line_first", [False, True])
def test_another_tag_does_not_vouch_for_a_line_that_reads_as_the_wrong_file(folder, monkeypatch, other_line_first):
    odd = "report.pdf \"Bob's draft\" `v2`"
    for file in ("report.pdf", "intended.pdf"):
        (folder / file).write_bytes(b"x")
    (folder / odd).symlink_to(folder / "intended.pdf")
    monkeypatch.chdir(folder)
    lines = [f"MEDIA: {odd}", "MEDIA: intended.pdf"]
    result, send = _tool_send("telegram:123", "\n".join(reversed(lines) if other_line_first else lines), require_media=True)
    send.assert_not_awaited()
    assert f"Nothing was sent: cannot attach {folder}/{odd} (the quotes" in result["error"]


@pytest.mark.parametrize("folder_as_written", ["", "./", "{folder}/./"])
@pytest.mark.parametrize("name", ["Makefile", "a'\"`"])
def test_a_line_tag_attaches_a_file_without_extension_however_its_folder_is_written(folder, monkeypatch, name, folder_as_written):
    (folder / name).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", f"MEDIA: {folder_as_written.format(folder=folder)}{name}", require_media=True)
    assert result["success"] is True
    assert [sent for sent, _ in send.await_args.kwargs["media_files"]] == [str((folder / name).resolve())]


@pytest.mark.parametrize("message, sent, text", [
    ('MEDIA: "chart.png" for you', ["chart.png"], "for you"), ("MEDIA: my notes.pdf.", ["my notes.pdf"], ""),
    ("MEDIA: my notes.pdf。", ["my notes.pdf"], "。"),
    ("MEDIA:chart.png MEDIA: my notes.pdf", ["chart.png", "my notes.pdf"], ""),
    ("see MEDIA: Makefile for report.pdf", ["Makefile"], "see  for report.pdf"),
])
def test_what_may_still_follow_a_tag_on_its_line(folder, monkeypatch, message, sent, text):
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", message, require_media=True)
    assert result["success"] is True
    assert [path for path, _ in send.await_args.kwargs["media_files"]] == [str((folder / name).resolve()) for name in sent]
    assert send.await_args.args[3].split() == text.split()


@pytest.mark.parametrize("start", ["", "Reports "])
@pytest.mark.parametrize("gap", [" ", " {folder}/"])
@pytest.mark.parametrize("files, tags, sent", [
    (["quarterly"], "MEDIA:quarterly report.pdfMEDIA:second.pdf", None),
    (["quarterly", "second.pdf"], "MEDIA:quarterly report.pdfMEDIA:second.pdf", None),
    (["quarterly report.pdf"], "MEDIA:quarterly report.pdfMEDIA:second.pdf", None),
    (["run.log"], "MEDIA:run.logMEDIA:second.pdf", None),
    (["quarterly", "quarterly report.pdf", "second.pdf"], "MEDIA:quarterly report.pdfMEDIA:second.pdf",
     ["quarterly report.pdf", "second.pdf"]),
    (["quarterly", "second.pdf"], "MEDIA:quarterly report.logMEDIA:second.pdf", None),
    (["quarterly", "quarterly report.log", "second.pdf"], "MEDIA:quarterly report.logMEDIA:second.pdf",
     ["quarterly report.log", "second.pdf"]),
])
def test_glued_tags_attach_every_file_or_nothing(folder, monkeypatch, start, gap, files, tags, sent):
    for name in files:
        (folder / name).write_bytes(b"x")
    monkeypatch.chdir(folder)
    result, send = _tool_send("telegram:123", start + tags.replace(":", ":" + gap.format(folder=folder), 1), require_media=True)
    if sent is None:
        send.assert_not_awaited()
        assert "Nothing was sent" in result["error"]
    else:
        assert [path for path, _ in send.await_args.kwargs["media_files"]] == [str((folder / name).resolve()) for name in sent]
        assert send.await_args.args[3].strip() == start.strip()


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
