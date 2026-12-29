"""``hermes send`` delivers the attachment it was asked for or fails without sending anything.

It used to exit 0 with only the text delivered when ``--file`` stood beside a message, and when ``MEDIA:`` held a
relative path, the form its own ``--help`` showed. The REAL CLI against the Bot API stand-in.
"""

from __future__ import annotations

import re
import shlex

import pytest

from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer

pytestmark = [pytest.mark.platforms("posix")]

_SENDS = ("sendMessage", "sendRichMessage", "sendPhoto", "sendDocument", "sendMediaGroup")


@pytest.fixture(scope="module")
def rig(tmp_path_factory):
    drv, llm = TelegramDriver(), FakeLLMServer()
    drv.start()
    llm.start()
    gw = GatewayUnderTest(tmp_path_factory.mktemp("send") / "rig", llm_base_url=llm.base_url,
                          config=drv.gateway_config(), env=drv.gateway_env(), ready=drv.connected)
    (gw.home / "report.pdf").write_bytes(b"%PDF-1.4 report")  # run_cli's working directory
    (gw.home / "my report.pdf").write_bytes(b"%PDF-1.4 my report")
    (gw.home / "build output.log").write_bytes(b"ok")
    (gw.home / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    try:
        yield drv, gw
    finally:
        llm.stop()
        drv.stop()


def _send(rig, *argv):
    drv, gw = rig
    before = len(drv.standin.calls_of(*_SENDS))
    result = gw.run_cli("send", "--to", "telegram", *argv)
    return result, [c.method for c in drv.standin.calls_of(*_SENDS)[before:]]


@pytest.mark.parametrize("argv, named", [
    (["Your report", "--file", "report.pdf"], "report.pdf"),
    (["Your report MEDIA:./missing.pdf"], "missing.pdf"),
    (["Your report MEDIA:missing.pdf"], "missing.pdf"),
    (["Your report MEDIA:/nowhere/missing.pdf"], "missing.pdf"),
    (["Your report MEDIA:/nowhere/run.log"], "run.log"),
    (["Your report MEDIA: https://example.com/download"], "example.com/download"),
    (["MEDIA: my gone file.pdf"], 'MEDIA:"'),
    (["MEDIA: report.pdf draft"], "report.pdf draft"),
    (["MEDIA: report.pdf `draft`"], "report.pdf `draft`"),
    (["MEDIA: report.pdf \"Bob's draft\" `v2`"], "report.pdf \"Bob's draft\" `v2`"),
    (["Your report MEDIA: my gone file.pdf"], "my gone file.pdf"),
    (["Both MEDIA:./report.pdf MEDIA:./missing.pdf"], "missing.pdf"),
])
def test_an_attachment_that_cannot_be_sent_fails_and_sends_nothing(rig, argv, named) -> None:
    result, sent = _send(rig, *argv)
    assert result.returncode != 0, result.stdout + result.stderr
    assert sent == []
    assert named in result.stderr


def test_a_relative_tag_in_backticks_is_sent_as_text(rig) -> None:
    result, sent = _send(rig, "Use `MEDIA:./report.pdf` to attach a report")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(sent) == 1 and sent[0] in ("sendMessage", "sendRichMessage")


def test_a_sentence_about_the_tag_is_sent_as_text(rig) -> None:
    result, sent = _send(rig, "the MEDIA: tag is documented")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(sent) == 1 and sent[0] in ("sendMessage", "sendRichMessage")


def test_an_existing_spaced_file_of_any_type_is_attached(rig) -> None:
    result, sent = _send(rig, "Build results MEDIA: build output.log to compare with last.pdf")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sendDocument" in sent


@pytest.mark.parametrize("tag", ["MEDIA:./report.pdf", "MEDIA:report.pdf", 'MEDIA: "my report.pdf"', "\nMEDIA: my report.pdf"])
def test_a_relative_path_is_read_from_the_working_directory(rig, tag) -> None:
    result, sent = _send(rig, f"Your report {tag}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sent == ["sendDocument"]


def test_the_media_example_in_help_works_as_printed(rig) -> None:
    help_text = rig[1].run_cli("send", "--help").stdout
    [example] = re.findall(r"^\s*hermes send --to telegram (.*MEDIA:.*)$", help_text, re.MULTILINE)
    result, sent = _send(rig, *shlex.split(example, comments=True))
    assert result.returncode == 0, result.stdout + result.stderr
    assert sent == ["sendPhoto"]


def test_an_upload_the_platform_refuses_is_not_a_success(rig) -> None:
    rig[0].standin.fail("sendDocument", {"ok": False, "error_code": 413, "description": "Request Entity Too Large"},
                        status=413, times=10)
    result, _ = _send(rig, "x" * 2000 + " MEDIA:./report.pdf")  # too long for a caption: the text goes first
    rig[0].standin.clear_faults()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "report.pdf" in result.stderr
