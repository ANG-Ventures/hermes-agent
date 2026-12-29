"""A file whose name ends in closing punctuation is attached under its own name, never a near-namesake."""

import asyncio
from unittest.mock import MagicMock

import pytest

from gateway.platforms.base import BasePlatformAdapter, validate_media_delivery_path
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig, _Tick


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEDIA_DELIVERY_STRICT", "0")
    return tmp_path


def _write(folder, *names):
    for name in names:
        (folder / name).write_bytes(b"x")


def _delivered(text):
    media, cleaned = BasePlatformAdapter.extract_media(text)
    return [path for path, _ in BasePlatformAdapter.filter_media_delivery_paths(media)], cleaned


@pytest.mark.parametrize("namesake", [False, True], ids=["alone", "beside-a-namesake"])
@pytest.mark.parametrize("name", ["Build checklist [final]", "plan[final]", "run(1)(2)", "report (v1.pdf)", "notes.", "notes.md.]"])
def test_the_exact_name_is_attached(folder, name, namesake):
    _write(folder, name, *([name[:-1]] if namesake else []))
    exact = str((folder / name).resolve())
    assert validate_media_delivery_path(exact) == exact
    for tag in (f"MEDIA:{exact}", f'MEDIA:"{exact}"', f"`MEDIA:{exact}`"):
        paths, cleaned = _delivered(f"see {tag} please")
        assert paths == [exact], tag
        assert cleaned.split() == ["see", "please"], tag
        assert BasePlatformAdapter.strip_media_directives_for_display(f"see {tag} please").split() == cleaned.split()


def test_punctuation_of_the_sentence_is_dropped_one_mark_at_a_time(folder):
    _write(folder, "plan [final]", "plan [final", "chart.png", "Makefile")
    for text, name in (("Ready: MEDIA:{}/plan [final].", "plan [final]"), ("(see MEDIA:{}/chart.png).", "chart.png"),
                       ("(see MEDIA:{}/Makefile).", "Makefile"), ("(see MEDIA:{}/chart.png.)", "chart.png")):
        assert _delivered(text.format(folder))[0] == [str((folder / name).resolve())]
    assert _delivered(f"(see MEDIA:{folder}/chart.png).")[1] == "(see )."


@pytest.mark.parametrize("shorter, name", [
    ("report.pdf", "report.pdf [final]"), ("report.pdf", "report.pdf copy (2)"),
    ("report.pdf [final]", "report.pdf [final]."), ("report.pdf", "report.pdf (team's copy)"),
    ("Makefile", "Makefile [Ace\u2019s copy]"),
    ("report.pdf_old", "report.pdf_old plan [v1.md]")])
def test_a_shorter_file_does_not_replace_the_exact_spaced_name(folder, shorter, name):
    _write(folder, shorter)
    assert _delivered(f"see MEDIA:{folder}/{name} please")[0] == [str((folder / shorter).resolve())]
    _write(folder, name)
    paths, cleaned = _delivered(f"see MEDIA:{folder}/{name} please")
    assert paths == [str((folder / name).resolve())] and cleaned.split() == ["see", "please"]


def test_a_refused_file_is_not_replaced_by_its_namesake(folder, monkeypatch):
    _write(folder, "plan [final]", "plan [final")
    monkeypatch.setattr("gateway.platforms.base._path_under_denied_prefix", lambda path: path.name.endswith("]"))
    assert validate_media_delivery_path(str(folder / "plan [final]")) is None


@pytest.mark.parametrize("name", ["report.pdf_old plan [final]", "Build checklist [final]", "Makefile", "my notes"])
def test_a_caption_that_ends_in_a_known_extension_adds_no_second_attachment(folder, name):
    _write(folder, name)
    media, cleaned = BasePlatformAdapter.extract_media(f"MEDIA:{folder}/{name} see appendix.md")
    assert [path for path, _ in media] == [str((folder / name).resolve())]
    assert cleaned == "see appendix.md"


@pytest.mark.parametrize("shorter, name", [
    ("report.pdf", "report.pdf copy (2)"), ("Makefile", "Makefile copy (2)"), ("report.pdf", "report.pdf(2)"),
    ("report.pdf", "report.pdf (team's copy)")])
def test_a_live_draft_never_takes_back_text_it_showed(folder, shorter, name):
    _write(folder, shorter, name)
    consumer = GatewayStreamConsumer(MagicMock(), "chat", StreamConsumerConfig(edit_interval=0, buffer_threshold=1))
    text = f"Attached: MEDIA:{folder}/{name} and here is what it says about the third quarter\nBye"
    shown = [""]
    for end in range(1, len(text) + 1):
        consumer._accumulated = text[:end]
        asyncio.run(consumer._media_paths.settle(text[:end]))
        if consumer._should_edit(_Tick()):
            shown.append(consumer._settled_display(text[:end]).rstrip())
    assert all(after.startswith(before) for before, after in zip(shown, shown[1:]))
    assert any(frame.endswith("third") for frame in shown), "a long caption still streams before its line ends"
