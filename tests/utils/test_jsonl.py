"""``utils.jsonl``: a file that grew is read on; one that is not the old file plus more is read whole (t_460611e3)."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from utils import jsonl


def _line(key: str, value: object = 0) -> str:
    return json.dumps({"key": key, "value": value}) + "\n"


@pytest.fixture
def parsed(monkeypatch) -> list:
    lines: list = []

    def loads(text):
        lines.append(text)
        return json.loads(text)

    monkeypatch.setattr(jsonl, "json", SimpleNamespace(loads=loads))
    return lines


def _append(path, text: str) -> None:
    with open(path, "ab") as fh:
        fh.write(text.encode("utf-8"))


def _values(path) -> dict:
    return {k: r["value"] for k, r in jsonl.read_keyed_jsonl(path, "key").items()}


def test_only_appended_lines_are_parsed_and_the_records_stay_the_same_objects(tmp_path, parsed):
    path = tmp_path / "a.jsonl"
    path.write_text("".join(_line(f"k{i}", i) for i in range(300)))
    before = jsonl.read_keyed_jsonl(path, "key")
    _append(path, _line("new", "\u00e9") + _line("k7", "later wins"))
    after = jsonl.read_keyed_jsonl(path, "key")
    assert len(parsed) == 302
    assert list(after) == [*before, "new"] and after["k7"]["value"] == "later wins"
    assert before["k7"]["value"] == 7 and "new" not in before   # a dict handed out earlier does not change
    assert all(after[k] is before[k] for k in before if k != "k7")
    after.clear()
    assert len(jsonl.read_keyed_jsonl(path, "key")) == 301 and len(parsed) == 302


def test_a_last_line_without_a_newline_is_read_again_when_the_file_grows(tmp_path, parsed):
    path = tmp_path / "a.jsonl"
    path.write_text(_line("a") + '{"key": "b", "val')
    assert _values(path) == {"a": 0}
    _append(path, 'ue": 1}')
    assert _values(path) == {"a": 0, "b": 1}
    _append(path, " torn")   # the same line goes on, and is no record any more
    assert _values(path) == {"a": 0}
    _append(path, "\n" + _line("c", 2))
    assert _values(path) == {"a": 0, "c": 2}
    assert parsed.count(_line("a").strip()) == 1


def _replaced(path, text: str) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(text)
    os.replace(temp, path)


def _rewritten(path, text: str) -> None:
    path.write_text(text)   # same inode


@pytest.mark.parametrize("write", [_replaced, _rewritten])
@pytest.mark.parametrize("keys", ["a", "xyz", "wxyz"], ids=["shorter", "same length", "longer"])
def test_a_file_that_is_not_the_old_one_plus_more_is_read_whole(tmp_path, write, keys):
    path = tmp_path / "a.jsonl"
    path.write_text(_line("a") + _line("b") + _line("c"))
    os.utime(path, (1000, 1000))
    assert _values(path) == {"a": 0, "b": 0, "c": 0}
    write(path, "".join(_line(k, 1) for k in keys))
    assert _values(path) == dict.fromkeys(keys, 1)


def test_an_append_that_is_not_utf8_raises_until_the_file_is_mended(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text(_line("a"))
    assert _values(path) == {"a": 0}
    with open(path, "ab") as fh:
        fh.write(b"\xff\n")
    for _ in range(2):
        with pytest.raises(ValueError):
            _values(path)
    path.write_text(_line("a") + _line("b"))
    assert _values(path) == {"a": 0, "b": 0}
